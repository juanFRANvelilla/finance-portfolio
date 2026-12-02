import logging
from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, status
from sqlalchemy import delete
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models.monthly_category_expense import MonthlyCategoryExpense
from app.schemas.expense import MonthlyExpensesResponse, UpdateExpenseItemAmountRequest
from app.services.expenses_service import (
    ExpenseCategoryNotFoundError,
    ExpenseItemNotFoundError,
    delete_expense_item,
    get_monthly_expenses,
    import_expenses_for_month,
    update_expense_item_amount,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/expenses", tags=["expenses"])


@router.get("/{year}/{month}", response_model=MonthlyExpensesResponse)
def get_expenses_by_month(
    year: int,
    month: int,
    source_type: str | None = Query(
        None,
        pattern="^(ACCOUNT|CARD)$",
        description="Filtrar por extracto: ACCOUNT (cuenta) o CARD (tarjeta)",
    ),
    db: Session = Depends(get_db),
) -> MonthlyExpensesResponse:
    """Devuelve el snapshot de gastos del mes consultado."""
    if not (1 <= month <= 12):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="El mes debe estar entre 1 y 12")
    return get_monthly_expenses(db, year, month, source_type=source_type)


@router.post("/{year}/{month}/import", response_model=MonthlyExpensesResponse)
async def import_expenses_excel(
    year: int,
    month: int,
    files: list[UploadFile] = File(...),
    db: Session = Depends(get_db),
) -> MonthlyExpensesResponse:
    """Importa Excel de Santander; solo guarda movimientos del mes indicado en la URL (el resto del fichero se ignora)."""
    if not (1 <= month <= 12):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="El mes debe estar entre 1 y 12")

    if not files:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Debes proporcionar al menos un fichero Excel")

    files_data: list[tuple[str, bytes]] = []
    for file in files:
        content = await file.read()
        files_data.append((file.filename or "unknown.xls", content))

    try:
        response = import_expenses_for_month(db, files_data, year, month)
        return response
    except Exception as e:
        logger.exception("Error importando ficheros de gastos para %s/%s: %s", year, month, e)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Error procesando los ficheros: {str(e)}")


@router.patch("/{year}/{month}/items", response_model=MonthlyExpensesResponse)
def update_expense_item_amount_endpoint(
    year: int,
    month: int,
    body: UpdateExpenseItemAmountRequest,
    source_type: str | None = Query(
        None,
        pattern="^(ACCOUNT|CARD)$",
        description="Misma vista filtrada que en el GET tras actualizar",
    ),
    db: Session = Depends(get_db),
) -> MonthlyExpensesResponse:
    """Actualiza el importe de un concepto del detalle expandido y recalcula el mes."""
    if not (1 <= month <= 12):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="El mes debe estar entre 1 y 12")
    try:
        return update_expense_item_amount(
            db,
            year,
            month,
            body.category,
            body.concept,
            body.amount,
            source_type=source_type,
        )
    except ExpenseCategoryNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No hay gastos de esa categoría en el mes")
    except ExpenseItemNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Concepto no encontrado en la categoría")


@router.delete("/{year}/{month}/items", response_model=MonthlyExpensesResponse)
def delete_expense_item_endpoint(
    year: int,
    month: int,
    category: str = Query(..., min_length=1, max_length=50),
    concept: str = Query(..., min_length=1, max_length=255),
    source_type: str | None = Query(
        None,
        pattern="^(ACCOUNT|CARD)$",
        description="Misma vista filtrada que en el GET tras borrar",
    ),
    db: Session = Depends(get_db),
) -> MonthlyExpensesResponse:
    """Elimina un concepto (línea del detalle expandido) y actualiza o borra la categoría si queda vacía."""
    if not (1 <= month <= 12):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="El mes debe estar entre 1 y 12")
    try:
        return delete_expense_item(db, year, month, category, concept, source_type=source_type)
    except ExpenseCategoryNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No hay gastos de esa categoría en el mes")
    except ExpenseItemNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Concepto no encontrado en la categoría")


@router.delete("/{year}/{month}", status_code=status.HTTP_204_NO_CONTENT)
def delete_expenses_by_month(
    year: int,
    month: int,
    db: Session = Depends(get_db),
) -> None:
    """Elimina los gastos registrados de un mes concreto."""
    db.execute(
        delete(MonthlyCategoryExpense).where(
            MonthlyCategoryExpense.year == year,
            MonthlyCategoryExpense.month == month,
        )
    )
    db.commit()
