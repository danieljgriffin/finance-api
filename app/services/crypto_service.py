from sqlalchemy.orm import Session
from app.models import CryptoWallet, CryptoBalanceSnapshot
from datetime import datetime
import httpx
from hdwallet import HDWallet
from hdwallet.cryptocurrencies import Bitcoin as BTC
from typing import List

class WalletSyncError(Exception):
    """An incomplete provider result cannot replace the last confirmed balance."""


class CryptoService:
    def __init__(self, db: Session):
        self.db = db
        self.MEMPOOL_API = "https://mempool.space/api"

    def validate_xpub(self, xpub: str) -> bool:
        try:
            hdwallet = HDWallet(cryptocurrency=BTC)
            # Try loading as xpub, zpub, or ypub
            # The library has specific methods but from_xpublic_key usually handles standard xpubs
            # For zpub/ypub we might need specific calls or the library auto-detects if we use the right one.
            # Let's try from_xpublic_key first, it often handles the base BIP32 serialization.
            # If that fails, we can't easily check zpub without knowing method existence (which we checked).
            # Based on library docs/behavior, let's try generic load or just xpub.
            # Try generic load first
            hdwallet.from_xpublic_key(xpub)
            return True
        except Exception:
            # If standard xpub load fails, check if it is a valid single address
            # 1. Single Address Check (Legacy, Nested Segwit, Native Segwit)
            if xpub.startswith("1") or xpub.startswith("3") or xpub.startswith("bc1"):
                # Basic length checks
                if 25 <= len(xpub) <= 90:
                    return True
            
            # 2. Extended Public Key Check (xpub, ypub, zpub, etc.)
            # These are Base58 strings usually starting with xpub, ypub, zpub, tpub, upub, vpub...
            # Length is constant 111 chars usually, but better to just check prefix and length range
            valid_prefixes = ["xpub", "ypub", "zpub", "tpub", "upub", "vpub"]
            if any(xpub.startswith(p) for p in valid_prefixes):
                 if 100 <= len(xpub) <= 120:
                     return True
                     
            return False

    def derive_addresses(self, xpub: str, count: int = 20) -> List[str]:
        """Derive addresses or return single address if input is not an xpub"""
        # If it looks like a single address, return it directly
        if xpub.startswith("1") or xpub.startswith("3") or xpub.startswith("bc1"):
            return [xpub]

        addresses = []
        try:
            import base58
            
            # Transform key for library compatibility (Force Root + XPUB Header)
            try:
                raw = base58.b58decode_check(xpub)
                data = list(raw)
                
                # 1. Header Fix: Convert ZPUB/YPUB to XPUB (0x0488B21E)
                # This ensures the library recognizes the key format
                if xpub.startswith("zpub") or xpub.startswith("ypub"):
                    data[0:4] = [0x04, 0x88, 0xB2, 0x1E]
                
                # 2. Depth Fix: Reset Depth, Parent Fingerprint, and Child Index to 0
                # This tricks the library into thinking this is a Root key (m/)
                # preventing "Hardened derivation path is invalid" errors when loading Account-level keys
                data[4] = 0 # Depth
                data[5:9] = [0, 0, 0, 0] # Parent Fingerprint
                data[9:13] = [0, 0, 0, 0] # Child Number
                
                key_to_load = base58.b58encode_check(bytes(data)).decode()
            except Exception:
                key_to_load = xpub

            # Use verified imports for robust derivation
            from hdwallet.hds import BIP32HD
            from hdwallet.addresses import P2WPKHAddress
            
            # Use HDWallet with BIP32HD + P2WPKHAddress explicitly
            # This configures the instance to handle keys without strict BIP44 path checking (BIP32HD)
            # and to generate Native Segwit addresses (P2WPKHAddress)
            hdwallet = HDWallet(cryptocurrency=BTC, hd=BIP32HD, address=P2WPKHAddress)
            hdwallet.from_xpublic_key(key_to_load)
            
            # Deriving external chain (receive) addresses: m/0/i
            for i in range(count):
                hdwallet.from_xpublic_key(key_to_load) # Reset to root
                # Manual derivation using protected _hd to bypass wrapper checks
                hdwallet._hd.drive(0) # External
                hdwallet._hd.drive(i) # Index
                addresses.append(hdwallet.address())
                
            # Change addresses: m/1/i
            for i in range(5):
                hdwallet.from_xpublic_key(key_to_load)
                hdwallet._hd.drive(1) # Change
                hdwallet._hd.drive(i) # Index
                addresses.append(hdwallet.address())
                
        except Exception:
            return []
            
        return addresses

    async def fetch_balance(self, addresses: List[str]) -> float:
        """Only return a balance after all derived addresses have responded."""
        if not addresses or len(addresses) != len(set(addresses)):
            raise WalletSyncError("Could not validate the wallet addresses.")
        total_sats = 0
        async with httpx.AsyncClient(timeout=10.0) as client:
            for address in addresses:
                try:
                    response = await client.get(f"{self.MEMPOOL_API}/address/{address}")
                    if response.status_code != 200:
                        raise WalletSyncError("Wallet provider unavailable. Try again later.")
                    data = response.json()
                    if data["address"] != address:
                        raise WalletSyncError("Wallet provider returned a different address.")
                    for section in ("chain_stats", "mempool_stats"):
                        funded = data[section]["funded_txo_sum"]
                        spent = data[section]["spent_txo_sum"]
                        if any(type(value) is not int or value < 0 for value in (funded, spent)):
                            raise WalletSyncError("Invalid wallet balance.")
                        total_sats += funded - spent
                except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                    raise WalletSyncError("Could not verify the full wallet balance.") from exc
        if total_sats < 0:
            raise WalletSyncError("Invalid wallet balance.")
        return total_sats / 100_000_000.0

    def record_balance(self, wallet: CryptoWallet, balance: float) -> None:
        """Stage the snapshot and linked holding in the same transaction."""
        self.db.add(CryptoBalanceSnapshot(wallet=wallet, balance=balance, currency="BTC"))
        wallet.last_synced_at = datetime.utcnow()
        wallet.status = "active"
        wallet.investment.holdings = balance
        wallet.investment.last_updated = wallet.last_synced_at

    async def sync_wallet(self, wallet: CryptoWallet) -> float:
        try:
            balance = await self.fetch_balance(self.derive_addresses(wallet.xpub))
        except WalletSyncError:
            wallet.status = "error"
            self.db.commit()
            raise
        self.record_balance(wallet, balance)
        self.db.commit()
        return balance
