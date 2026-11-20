"""
Formula COGS Router — Authenticated persistence for raw materials, append-only
material prices, products, extra per-piece costs, draft formula versions, and rows.
"""
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, text
from sqlalchemy.exc import IntegrityError

from dependencies import get_current_user

router = APIRouter(
    prefix="/api/formula-cogs",
    tags=["formula-cogs"],
    dependencies=[Depends(get_current_user)],
)

DECIMAL_4 = Decimal("0.0001")


class MaterialInUseError(Exception):
    """Raised when DB ON DELETE RESTRICT prevents deleting a referenced material."""


class MaterialIn(BaseModel):
    id: str = Field(..., min_length=1, max_length=128)
    name: str = Field(..., min_length=1, max_length=255)
    unit: Literal["g", "ml"]
    density: float = Field(..., gt=0)
    supplier: Optional[str] = Field(None, max_length=255)
    is_active: bool = True


class MaterialPriceIn(BaseModel):
    id: Optional[str] = Field(None, max_length=128)
    material_id: str = Field(..., min_length=1, max_length=128)
    pack_qty: float = Field(..., ge=0)
    pack_price: float = Field(..., ge=0)
    effective_from: Optional[str] = Field(None, max_length=64)
    note: Optional[str] = Field(None, max_length=1000)


class ProductIn(BaseModel):
    id: str = Field(..., min_length=1, max_length=128)
    name: str = Field(..., min_length=1, max_length=255)
    sell_unit: Literal["g", "ml"]
    fill_amount: float = Field(..., ge=0)
    measured_fill_g: Optional[float] = Field(None, ge=0)
    selling_price: float = Field(0, ge=0)


class ProductCostIn(BaseModel):
    id: Optional[str] = Field(None, max_length=128)
    product_id: str = Field(..., min_length=1, max_length=128)
    label: str = Field(..., min_length=1, max_length=128)
    amount_per_piece: float = Field(..., ge=0)


class FormulaVersionIn(BaseModel):
    id: str = Field(..., min_length=1, max_length=128)
    product_id: str = Field(..., min_length=1, max_length=128)
    version_no: int = Field(1, ge=1)
    status: str = Field("draft", min_length=1, max_length=32)


class FormulaRowIn(BaseModel):
    id: str = Field(..., min_length=1, max_length=128)
    formula_version_id: str = Field(..., min_length=1, max_length=128)
    material_id: str = Field(..., min_length=1, max_length=128)
    phase: str = Field("Active", min_length=1, max_length=128)
    pct: float = Field(..., ge=0, le=100)
    is_trace: bool = False
    note: Optional[str] = Field(None, max_length=1000)
    sort_order: int = Field(0, ge=0)


class FormulaCogsSaveRequest(BaseModel):
    expected_updated_at: Optional[str] = Field(None, max_length=64)
    force: bool = False
    materials: list[MaterialIn] = Field(default_factory=list, max_length=500)
    material_prices: list[MaterialPriceIn] = Field(default_factory=list, max_length=2000)
    products: list[ProductIn] = Field(default_factory=list, max_length=100)
    product_costs: list[ProductCostIn] = Field(default_factory=list, max_length=500)
    formula_versions: list[FormulaVersionIn] = Field(default_factory=list, max_length=500)
    formula_rows: list[FormulaRowIn] = Field(default_factory=list, max_length=2000)


def _prepare_db_session(db, owner_id: int) -> None:
    dialect = db.bind.dialect.name if db.bind is not None else ""
    if dialect == "postgresql":
        db.execute(
            text("SELECT set_config('app.current_user_id', :uid, true)"),
            {"uid": str(owner_id)},
        )
    elif dialect == "sqlite":
        db.execute(text("PRAGMA foreign_keys = ON"))


def _format_ts(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _to_dec4(value: float | Decimal) -> Decimal:
    return Decimal(str(value)).quantize(DECIMAL_4)


def _to_float(value: Optional[Decimal | float | int]) -> Optional[float]:
    if value is None:
        return None
    return float(value)


def _get_owner_max_updated_at(db, owner_id: int) -> Optional[datetime]:
    from database import (
        FormulaMaterial,
        FormulaMaterialPrice,
        FormulaProduct,
        FormulaProductCost,
        FormulaVersion,
        FormulaRow,
    )

    candidates = []
    for model in (
        FormulaMaterial,
        FormulaMaterialPrice,
        FormulaProduct,
        FormulaProductCost,
        FormulaVersion,
        FormulaRow,
    ):
        dt = db.query(func.max(model.updated_at)).filter(model.owner_id == owner_id).scalar()
        if dt is not None:
            candidates.append(dt)
    return max(candidates) if candidates else None


def _serialize_snapshot(db, owner_id: int) -> dict:
    from database import (
        FormulaMaterial,
        FormulaMaterialPrice,
        FormulaProduct,
        FormulaProductCost,
        FormulaVersion,
        FormulaRow,
    )

    materials = (
        db.query(FormulaMaterial)
        .filter(FormulaMaterial.owner_id == owner_id)
        .order_by(FormulaMaterial.created_at.asc(), FormulaMaterial.id.asc())
        .all()
    )
    material_prices = (
        db.query(FormulaMaterialPrice)
        .filter(FormulaMaterialPrice.owner_id == owner_id)
        .order_by(FormulaMaterialPrice.effective_from.asc(), FormulaMaterialPrice.id.asc())
        .all()
    )
    products = (
        db.query(FormulaProduct)
        .filter(FormulaProduct.owner_id == owner_id)
        .order_by(FormulaProduct.created_at.asc(), FormulaProduct.id.asc())
        .all()
    )
    product_costs = (
        db.query(FormulaProductCost)
        .filter(FormulaProductCost.owner_id == owner_id)
        .order_by(FormulaProductCost.id.asc())
        .all()
    )
    formula_versions = (
        db.query(FormulaVersion)
        .filter(FormulaVersion.owner_id == owner_id)
        .order_by(FormulaVersion.product_id.asc(), FormulaVersion.version_no.asc())
        .all()
    )
    formula_rows = (
        db.query(FormulaRow)
        .filter(FormulaRow.owner_id == owner_id)
        .order_by(
            FormulaRow.formula_version_id.asc(),
            FormulaRow.sort_order.asc(),
            FormulaRow.id.asc(),
        )
        .all()
    )

    has_data = bool(materials or products)
    max_updated = _get_owner_max_updated_at(db, owner_id) if has_data else None

    return {
        "has_data": has_data,
        "updated_at": _format_ts(max_updated),
        "materials": [
            {
                "id": m.id,
                "name": m.name,
                "unit": m.unit,
                "density": _to_float(m.density),
                "supplier": m.supplier,
                "is_active": bool(m.is_active),
            }
            for m in materials
        ],
        "material_prices": [
            {
                "id": p.id,
                "material_id": p.material_id,
                "pack_qty": _to_float(p.pack_qty),
                "pack_price": _to_float(p.pack_price),
                "effective_from": _format_ts(p.effective_from),
                "note": p.note,
            }
            for p in material_prices
        ],
        "products": [
            {
                "id": p.id,
                "name": p.name,
                "sell_unit": p.sell_unit,
                "fill_amount": _to_float(p.fill_amount),
                "measured_fill_g": _to_float(p.measured_fill_g),
                "selling_price": _to_float(p.selling_price),
            }
            for p in products
        ],
        "product_costs": [
            {
                "id": c.id,
                "product_id": c.product_id,
                "label": c.label,
                "amount_per_piece": _to_float(c.amount_per_piece),
            }
            for c in product_costs
        ],
        "formula_versions": [
            {
                "id": v.id,
                "product_id": v.product_id,
                "version_no": v.version_no,
                "status": v.status,
            }
            for v in formula_versions
        ],
        "formula_rows": [
            {
                "id": r.id,
                "formula_version_id": r.formula_version_id,
                "material_id": r.material_id,
                "phase": r.phase,
                "pct": _to_float(r.pct),
                "is_trace": bool(r.is_trace),
                "note": r.note,
                "sort_order": r.sort_order,
            }
            for r in formula_rows
        ],
    }


def _pick_latest_incoming_prices(price_rows: list[MaterialPriceIn]) -> dict[str, MaterialPriceIn]:
    latest_by_mat: dict[str, MaterialPriceIn] = {}
    latest_ts_by_mat: dict[str, str] = {}
    for price in price_rows:
        eff_key = price.effective_from or ""
        prev_key = latest_ts_by_mat.get(price.material_id)
        if prev_key is None or eff_key >= prev_key:
            latest_by_mat[price.material_id] = price
            latest_ts_by_mat[price.material_id] = eff_key
    return latest_by_mat


def _write_snapshot(db, owner_id: int, payload: FormulaCogsSaveRequest, save_ts: datetime) -> None:
    from database import (
        FormulaMaterial,
        FormulaMaterialPrice,
        FormulaProduct,
        FormulaProductCost,
        FormulaVersion,
        FormulaRow,
    )

    # 1. Upsert materials (deferred deletion happens after formula_rows sync)
    existing_materials = {
        m.id: m for m in db.query(FormulaMaterial).filter(FormulaMaterial.owner_id == owner_id).all()
    }
    max_mat_created = max((m.created_at for m in existing_materials.values()), default=None)
    mat_created_base = (
        save_ts
        if max_mat_created is None or save_ts > max_mat_created
        else max_mat_created + timedelta(microseconds=1)
    )
    for idx, mat in enumerate(payload.materials):
        existing = existing_materials.get(mat.id)
        if existing is not None:
            existing.name = mat.name
            existing.unit = mat.unit
            existing.density = _to_dec4(mat.density)
            existing.supplier = mat.supplier
            existing.is_active = mat.is_active
            existing.updated_at = save_ts
        else:
            db.add(
                FormulaMaterial(
                    owner_id=owner_id,
                    id=mat.id,
                    name=mat.name,
                    unit=mat.unit,
                    density=_to_dec4(mat.density),
                    supplier=mat.supplier,
                    is_active=mat.is_active,
                    created_at=mat_created_base + timedelta(microseconds=idx),
                    updated_at=save_ts,
                )
            )
    db.flush()

    # 2. Append-only material_prices: never overwrite historical rows
    latest_incoming_prices = _pick_latest_incoming_prices(payload.material_prices)
    for mat in payload.materials:
        incoming_price = latest_incoming_prices.get(mat.id)
        if incoming_price is None:
            continue
        existing_prices = (
            db.query(FormulaMaterialPrice)
            .filter(
                FormulaMaterialPrice.owner_id == owner_id,
                FormulaMaterialPrice.material_id == mat.id,
            )
            .order_by(FormulaMaterialPrice.effective_from.desc(), FormulaMaterialPrice.id.desc())
            .all()
        )
        latest_db = existing_prices[0] if existing_prices else None
        new_qty = _to_dec4(incoming_price.pack_qty)
        new_price = _to_dec4(incoming_price.pack_price)
        changed = (
            latest_db is None
            or Decimal(latest_db.pack_qty).quantize(DECIMAL_4) != new_qty
            or Decimal(latest_db.pack_price).quantize(DECIMAL_4) != new_price
        )
        if changed:
            used_ids = {p.id for p in existing_prices}
            seq = len(existing_prices) + 1
            price_id = f"{mat.id}:p{seq}"
            while price_id in used_ids:
                seq += 1
                price_id = f"{mat.id}:p{seq}"
            effective_dt = save_ts
            if latest_db is not None and effective_dt <= latest_db.effective_from:
                effective_dt = latest_db.effective_from + timedelta(microseconds=1)
            db.add(
                FormulaMaterialPrice(
                    owner_id=owner_id,
                    id=price_id,
                    material_id=mat.id,
                    pack_qty=new_qty,
                    pack_price=new_price,
                    effective_from=effective_dt,
                    note=incoming_price.note,
                    created_at=save_ts,
                    updated_at=save_ts,
                )
            )
    db.flush()

    # 3. Upsert products, product_costs, and formula_versions
    existing_products = {
        p.id: p for p in db.query(FormulaProduct).filter(FormulaProduct.owner_id == owner_id).all()
    }
    max_prod_created = max((p.created_at for p in existing_products.values()), default=None)
    prod_created_base = (
        save_ts
        if max_prod_created is None or save_ts > max_prod_created
        else max_prod_created + timedelta(microseconds=1)
    )
    for idx, prod in enumerate(payload.products):
        existing_prod = existing_products.get(prod.id)
        measured_val = _to_dec4(prod.measured_fill_g) if prod.measured_fill_g is not None else None
        if existing_prod is not None:
            existing_prod.name = prod.name
            existing_prod.sell_unit = prod.sell_unit
            existing_prod.fill_amount = _to_dec4(prod.fill_amount)
            existing_prod.measured_fill_g = measured_val
            existing_prod.selling_price = _to_dec4(prod.selling_price)
            existing_prod.updated_at = save_ts
        else:
            db.add(
                FormulaProduct(
                    owner_id=owner_id,
                    id=prod.id,
                    name=prod.name,
                    sell_unit=prod.sell_unit,
                    fill_amount=_to_dec4(prod.fill_amount),
                    measured_fill_g=measured_val,
                    selling_price=_to_dec4(prod.selling_price),
                    created_at=prod_created_base + timedelta(microseconds=idx),
                    updated_at=save_ts,
                )
            )
    db.flush()

    existing_costs = {
        (c.product_id, c.label): c
        for c in db.query(FormulaProductCost).filter(FormulaProductCost.owner_id == owner_id).all()
    }
    incoming_cost_keys = {(c.product_id, c.label) for c in payload.product_costs}
    for key, cost_obj in existing_costs.items():
        if key not in incoming_cost_keys:
            db.delete(cost_obj)
    db.flush()

    for cost in payload.product_costs:
        key = (cost.product_id, cost.label)
        existing_cost = existing_costs.get(key)
        if existing_cost is not None:
            existing_cost.amount_per_piece = _to_dec4(cost.amount_per_piece)
            existing_cost.updated_at = save_ts
        else:
            db.add(
                FormulaProductCost(
                    owner_id=owner_id,
                    id=cost.id or f"{cost.product_id}:{cost.label}",
                    product_id=cost.product_id,
                    label=cost.label,
                    amount_per_piece=_to_dec4(cost.amount_per_piece),
                    created_at=save_ts,
                    updated_at=save_ts,
                )
            )

    existing_versions = {
        v.id: v for v in db.query(FormulaVersion).filter(FormulaVersion.owner_id == owner_id).all()
    }
    for ver in payload.formula_versions:
        existing_ver = existing_versions.get(ver.id)
        if existing_ver is not None:
            existing_ver.product_id = ver.product_id
            existing_ver.version_no = ver.version_no
            existing_ver.status = ver.status
            existing_ver.updated_at = save_ts
        else:
            db.add(
                FormulaVersion(
                    owner_id=owner_id,
                    id=ver.id,
                    product_id=ver.product_id,
                    version_no=ver.version_no,
                    status=ver.status,
                    created_at=save_ts,
                    updated_at=save_ts,
                )
            )
    db.flush()

    # 4. Sync formula_rows atomically before checking unused material deletions
    existing_rows = {
        r.id: r for r in db.query(FormulaRow).filter(FormulaRow.owner_id == owner_id).all()
    }
    incoming_row_ids = {r.id for r in payload.formula_rows}
    for row_id, row_obj in existing_rows.items():
        if row_id not in incoming_row_ids:
            db.delete(row_obj)
    db.flush()

    for row in payload.formula_rows:
        existing_row = existing_rows.get(row.id)
        if existing_row is not None:
            existing_row.formula_version_id = row.formula_version_id
            existing_row.material_id = row.material_id
            existing_row.phase = row.phase
            existing_row.pct = _to_dec4(row.pct)
            existing_row.is_trace = row.is_trace
            existing_row.note = row.note
            existing_row.sort_order = row.sort_order
            existing_row.updated_at = save_ts
        else:
            db.add(
                FormulaRow(
                    owner_id=owner_id,
                    id=row.id,
                    formula_version_id=row.formula_version_id,
                    material_id=row.material_id,
                    phase=row.phase,
                    pct=_to_dec4(row.pct),
                    is_trace=row.is_trace,
                    note=row.note,
                    sort_order=row.sort_order,
                    created_at=save_ts,
                    updated_at=save_ts,
                )
            )
    db.flush()

    # 5. Remove deleted products (if any)
    incoming_product_ids = {p.id for p in payload.products}
    for prod_id, prod_obj in existing_products.items():
        if prod_id not in incoming_product_ids:
            db.delete(prod_obj)
    db.flush()

    # 6. Remove deleted materials; ON DELETE RESTRICT rejects in-use deletions
    incoming_material_ids = {m.id for m in payload.materials}
    for mat_id, mat_obj in existing_materials.items():
        if mat_id not in incoming_material_ids:
            db.delete(mat_obj)
    try:
        db.flush()
    except IntegrityError as exc:
        raise MaterialInUseError(
            "Cannot delete material that is referenced by a formula row."
        ) from exc


@router.get("")
def get_formula_cogs(current_user: dict = Depends(get_current_user)):
    """Load the authenticated user's Formula COGS inputs (or empty flag)."""
    from database import SessionLocal

    db = SessionLocal()
    try:
        _prepare_db_session(db, current_user["id"])
        return _serialize_snapshot(db, current_user["id"])
    finally:
        db.close()


@router.put("")
def save_formula_cogs(
    payload: FormulaCogsSaveRequest,
    current_user: dict = Depends(get_current_user),
):
    """Persist Formula COGS inputs in one transaction with optimistic concurrency."""
    from database import SessionLocal, FormulaMaterial, FormulaProduct

    owner_id = current_user["id"]
    db = SessionLocal()
    try:
        _prepare_db_session(db, owner_id)
        has_existing = (
            db.query(FormulaMaterial.id).filter(FormulaMaterial.owner_id == owner_id).first() is not None
            or db.query(FormulaProduct.id).filter(FormulaProduct.owner_id == owner_id).first() is not None
        )
        current_max = _get_owner_max_updated_at(db, owner_id) if has_existing else None
        current_ts_str = _format_ts(current_max)

        if not payload.force and payload.expected_updated_at != current_ts_str:
            db.rollback()
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "CONFLICT",
                    "message": "Formula data was modified in another session. Reload to get the latest version.",
                    "server_updated_at": current_ts_str,
                },
            )

        save_ts = datetime.utcnow()
        if current_max is not None and save_ts <= current_max:
            save_ts = current_max + timedelta(microseconds=1)

        _write_snapshot(db, owner_id, payload, save_ts)
        db.commit()
        return _serialize_snapshot(db, owner_id)
    except HTTPException:
        raise
    except MaterialInUseError as exc:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail={
                "code": "MATERIAL_IN_USE",
                "message": str(exc),
            },
        )
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=422, detail="Formula data failed database validation.")
    finally:
        db.close()


@router.post("/import")
def import_formula_cogs(
    payload: FormulaCogsSaveRequest,
    current_user: dict = Depends(get_current_user),
):
    """Idempotent one-time import from browser localStorage when server is empty."""
    from database import SessionLocal, FormulaMaterial, FormulaProduct

    owner_id = current_user["id"]
    db = SessionLocal()
    try:
        _prepare_db_session(db, owner_id)
        has_existing = (
            db.query(FormulaMaterial.id).filter(FormulaMaterial.owner_id == owner_id).first() is not None
            or db.query(FormulaProduct.id).filter(FormulaProduct.owner_id == owner_id).first() is not None
        )
        if has_existing:
            snapshot = _serialize_snapshot(db, owner_id)
            return {
                "imported": False,
                "already_populated": True,
                **snapshot,
            }

        save_ts = datetime.utcnow()
        _write_snapshot(db, owner_id, payload, save_ts)
        db.commit()
        snapshot = _serialize_snapshot(db, owner_id)
        return {
            "imported": True,
            "already_populated": False,
            **snapshot,
        }
    except HTTPException:
        raise
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=422, detail="Imported formula data failed database validation.")
    finally:
        db.close()
