from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.database import get_db
from app.dependencies import get_current_user_id
from app.models import Investment, CryptoWallet, User
from app.services.crypto_service import CryptoService, WalletSyncError
from app.utils.runtime import require_remote_data_enabled

router = APIRouter(prefix="/crypto", tags=["crypto"])


class ConnectCryptoRequest(BaseModel):
    platform_id: str
    name: str
    xpub: str


@router.post("/connect-investment")
async def connect_crypto_investment(
    request: ConnectCryptoRequest,
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id),
):
    """Verify the entire balance before creating any wallet or placeholder holding."""
    require_remote_data_enabled()
    service = CryptoService(db)
    if not service.validate_xpub(request.xpub):
        raise HTTPException(status_code=400, detail="Invalid wallet address or extended public key.")
    addresses = service.derive_addresses(request.xpub)
    if not addresses:
        raise HTTPException(status_code=400, detail="Unable to read this wallet address or key.")
    try:
        balance = await service.fetch_balance(addresses)
    except WalletSyncError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    db.query(User.id).filter_by(id=user_id).with_for_update().one()
    duplicate_wallet = db.query(CryptoWallet).join(Investment).filter(
        Investment.user_id == user_id, CryptoWallet.xpub == request.xpub,
    ).first()
    existing_holding = db.query(Investment).filter_by(
        user_id=user_id, platform=request.platform_id, name=request.name,
    ).first()
    if duplicate_wallet or existing_holding:
        raise HTTPException(status_code=409, detail="This wallet or investment name is already in use.")

    investment = Investment(user_id=user_id, platform=request.platform_id, name=request.name, symbol="BTC")
    wallet = CryptoWallet(investment=investment, xpub=request.xpub)
    db.add(wallet)
    service.record_balance(wallet, balance)
    db.commit()
    return {
        "status": "success",
        "investment_id": investment.id,
        "wallet_id": wallet.id,
        "message": "Wallet connected and balance updated.",
    }


@router.post("/{wallet_id}/sync")
async def sync_wallet_endpoint(
    wallet_id: int,
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user_id),
):
    require_remote_data_enabled()
    wallet = db.query(CryptoWallet).join(Investment).filter(
        CryptoWallet.id == wallet_id, Investment.user_id == user_id,
    ).first()
    if not wallet:
        raise HTTPException(status_code=404, detail="Wallet not found")
    try:
        await CryptoService(db).sync_wallet(wallet)
    except WalletSyncError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"status": "success"}
