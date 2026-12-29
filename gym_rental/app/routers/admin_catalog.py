"""Router каталога: /admin/catalog

- Список с пагинацией, фильтром по size/type, поиском по name
- CRUD: создание, редактирование, удаление
- Загрузка картинки с локальной машины
- Отображение статуса: свободен / забронирован / продан
"""

from fastapi import APIRouter, Request, Depends, Form, UploadFile, File, HTTPException, Query
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import or_
from datetime import date
import os
import math

from app.database import SessionLocal
from app.models.catalog import Catalog
from app.models.booking import Booking
from app.models.sale import Sale
from app.routers.auth import get_current_user, generate_csrf_token, verify_csrf_token
from app.services.upload_service import save_upload, delete_file
from app.schemas.catalog import CatalogCreateForm, CatalogUpdateForm
from app.services.inventory_service import lock_catalog_item

router = APIRouter(prefix="/admin/catalog")

# Количество товаров на странице
PER_PAGE = 20


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def get_item_status(item: Catalog, db: Session) -> str:
    """Определяет статус товара: sold / booked / free."""
    if item.is_sold:
        return "sold"
    today = date.today()
    active_booking = (
        db.query(Booking)
        .filter(
            Booking.catalog_id == item.id,
            Booking.status == "active",
            Booking.data_start <= today,
            Booking.data_finish >= today,
        )
        .first()
    )
    if active_booking:
        return "booked"
    return "free"


STATUS_LABELS = {
    "free": ("свободен", "success"),
    "booked": ("забронирован", "warning"),
    "sold": ("продан", "danger"),
}


@router.get("", response_class=HTMLResponse)
async def catalog_list(
    request: Request,
    page: int = Query(1, ge=1),
    size_range: str | None = Query(None),
    type: str | None = Query(None),
    search: str | None = Query(None),
    has_rhinestones: str | None = Query(None),
    db: Session = Depends(get_db),
):
    """Список товаров с пагинацией и фильтрами."""
    user = get_current_user(request, db)
    if user is None:
        return RedirectResponse(url="/login", status_code=303)

    csrf_token = generate_csrf_token(request)

    query = db.query(Catalog)

    # Фильтр по диапазону размеров. Нижняя граница включается,
    # верхняя исключается, кроме последнего диапазона 140–156.
    size_ranges = {
        "90-110": (90, 110, False),
        "110-120": (110, 120, False),
        "120-130": (120, 130, False),
        "130-140": (130, 140, False),
        "140-156": (140, 156, True),
    }
    if size_range not in (None, "") and size_range not in size_ranges:
        raise HTTPException(status_code=422, detail="Некорректный диапазон размеров")

    if size_range:
        lower, upper, include_upper = size_ranges[size_range]
        if include_upper:
            query = query.filter(Catalog.size >= lower, Catalog.size <= upper)
        else:
            query = query.filter(Catalog.size >= lower, Catalog.size < upper)

    # Фильтр по типу
    if type and type in ("rent", "sale"):
        query = query.filter(Catalog.type == type)

    # Поиск по названию
    if search:
        query = query.filter(Catalog.name.ilike(f"%{search}%"))
    if has_rhinestones in ("true", "false"):
        query = query.filter(Catalog.has_rhinestones.is_(has_rhinestones == "true"))

    total = query.count()
    items = (
        query.order_by(Catalog.id.desc())
        .offset((page - 1) * PER_PAGE)
        .limit(PER_PAGE)
        .all()
    )

    # Получаем занятые сегодня товары одним запросом вместо запроса на каждый элемент.
    item_ids = [item.id for item in items]
    booked_ids = set()
    if item_ids:
        booked_ids = {
            row[0]
            for row in db.query(Booking.catalog_id).filter(
                Booking.catalog_id.in_(item_ids),
                Booking.status == "active",
                Booking.data_start <= date.today(),
                Booking.data_finish >= date.today(),
            ).all()
        }

    items_with_status = []
    for item in items:
        status = "sold" if item.is_sold else ("booked" if item.id in booked_ids else "free")
        label, badge = STATUS_LABELS[status]
        items_with_status.append({
            "item": item,
            "status": status,
            "status_label": label,
            "status_badge": badge,
        })

    total_pages = (total + PER_PAGE - 1) // PER_PAGE

    return request.app.state.templates.TemplateResponse(
        "catalog/list.html",
        {
            "request": request,
            "current_user": user,
            "active_page": "catalog",
            "csrf_token": csrf_token,
            "items": items_with_status,
            "page": page,
            "total_pages": total_pages,
            "total": total,
            "filters": {"size_range": size_range, "type": type, "search": search, "has_rhinestones": has_rhinestones},
        },
    )


@router.get("/new", response_class=HTMLResponse)
async def catalog_new(request: Request, db: Session = Depends(get_db)):
    """Форма создания нового товара."""
    user = get_current_user(request, db)
    if user is None:
        return RedirectResponse(url="/login", status_code=303)

    csrf_token = generate_csrf_token(request)
    return request.app.state.templates.TemplateResponse(
        "catalog/form.html",
        {
            "request": request,
            "current_user": user,
            "active_page": "catalog",
            "csrf_token": csrf_token,
            "item": None,
            "errors": None,
        },
    )


@router.post("/new", response_class=HTMLResponse)
async def catalog_create(
    request: Request,
    name: str = Form(...),
    size: int = Form(...),
    price: float = Form(...),
    type: str = Form(...),
    is_sold: str = Form("0"),
    has_rhinestones: str = Form("0"),
    image: UploadFile = File(...),
    csrf_token: str = Form(...),
    db: Session = Depends(get_db),
):
    """Обработка создания товара с загрузкой картинки."""
    user = get_current_user(request, db)
    if user is None:
        return RedirectResponse(url="/login", status_code=303)

    if not verify_csrf_token(request, csrf_token):
        raise HTTPException(status_code=403, detail="Ошибка CSRF")

    # Валидация
    errors = []
    if is_sold == "1":
        errors.append("Продажа оформляется через раздел «Продажи»")
    if not name or len(name) > 200:
        errors.append("Название обязательно (до 200 символов)")
    if size < 1 or size > 200:
        errors.append("Размер должен быть от 1 до 200")
    if not math.isfinite(price) or price <= 0:
        errors.append("Цена должна быть больше 0")
    if type not in ("rent", "sale"):
        errors.append("Тип должен быть rent или sale")

    if errors:
        csrf_token = generate_csrf_token(request)
        return request.app.state.templates.TemplateResponse(
            "catalog/form.html",
            {
                "request": request,
                "current_user": user,
                "active_page": "catalog",
                "csrf_token": csrf_token,
                "item": None,
                "errors": errors,
            },
            status_code=400,
        )

    # Загрузка картинки
    try:
        rel_path = await save_upload(image)
    except HTTPException as e:
        csrf_token = generate_csrf_token(request)
        return request.app.state.templates.TemplateResponse(
            "catalog/form.html",
            {
                "request": request,
                "current_user": user,
                "active_page": "catalog",
                "csrf_token": csrf_token,
                "item": None,
                "errors": [e.detail],
            },
            status_code=400,
        )

    # Создаём товар
    item = Catalog(
        name=name,
        size=size,
        price=price,
        type=type,
        path=rel_path,
        is_sold=False,
        has_rhinestones=(has_rhinestones == "1"),
    )
    db.add(item)
    db.commit()

    return RedirectResponse(url="/admin/catalog", status_code=303)


@router.get("/{item_id}/edit", response_class=HTMLResponse)
async def catalog_edit(request: Request, item_id: int, db: Session = Depends(get_db)):
    """Форма редактирования товара."""
    user = get_current_user(request, db)
    if user is None:
        return RedirectResponse(url="/login", status_code=303)

    item = db.query(Catalog).filter(Catalog.id == item_id).first()
    if item is None:
        raise HTTPException(status_code=404, detail="Товар не найден")

    csrf_token = generate_csrf_token(request)
    booking_history = (
        db.query(Booking)
        .options(joinedload(Booking.person))
        .filter(Booking.catalog_id == item.id)
        .order_by(Booking.data_start.desc(), Booking.id.desc())
        .all()
    )
    return request.app.state.templates.TemplateResponse(
        "catalog/form.html",
        {
            "request": request,
            "current_user": user,
            "active_page": "catalog",
            "csrf_token": csrf_token,
            "item": item,
            "booking_history": booking_history,
            "errors": None,
        },
    )


@router.post("/{item_id}/edit", response_class=HTMLResponse)
async def catalog_update(
    request: Request,
    item_id: int,
    name: str = Form(...),
    size: int = Form(...),
    price: float = Form(...),
    type: str = Form(...),
    is_sold: str = Form("0"),
    has_rhinestones: str = Form("0"),
    image: UploadFile | None = File(None),
    csrf_token: str = Form(...),
    db: Session = Depends(get_db),
):
    """Обработка редактирования товара."""
    user = get_current_user(request, db)
    if user is None:
        return RedirectResponse(url="/login", status_code=303)

    if not verify_csrf_token(request, csrf_token):
        raise HTTPException(status_code=403, detail="Ошибка CSRF")

    item = db.query(Catalog).filter(Catalog.id == item_id).first()
    if item is None:
        raise HTTPException(status_code=404, detail="Товар не найден")
    item = lock_catalog_item(db, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Товар не найден")

    # Валидация
    errors = []
    if not name or len(name) > 200:
        errors.append("Название обязательно (до 200 символов)")
    if size < 1 or size > 200:
        errors.append("Размер должен быть от 1 до 200")
    if not math.isfinite(price) or price <= 0:
        errors.append("Цена должна быть конечным числом больше 0")
    if type not in ("rent", "sale"):
        errors.append("Тип должен быть rent или sale")

    if errors:
        csrf_token = generate_csrf_token(request)
        return request.app.state.templates.TemplateResponse(
            "catalog/form.html",
            {
                "request": request,
                "current_user": user,
                "active_page": "catalog",
                "csrf_token": csrf_token,
                "item": item,
                "errors": errors,
            },
            status_code=400,
        )

    # Тип товара и признак продажи должны соответствовать связанным операциям.
    existing_sales = db.query(Sale.id).filter(Sale.catalog_id == item.id).first()
    existing_bookings = db.query(Booking.id).filter(Booking.catalog_id == item.id).first()
    if type == "rent" and existing_sales:
        errors.append("Нельзя перевести товар в прокат: по нему уже есть продажа")
    if type == "sale" and existing_bookings:
        errors.append("Нельзя перевести товар в продажу: по нему есть бронирования")
    if existing_sales and is_sold != "1":
        errors.append("Нельзя снять статус «продан»: по товару зарегистрирована продажа")
    if is_sold == "1" and not existing_sales:
        errors.append("Продажа оформляется через раздел «Продажи»")
    if is_sold == "1" and existing_bookings:
        active_booking = db.query(Booking.id).filter(
            Booking.catalog_id == item.id,
            Booking.status == "active",
        ).first()
        if active_booking:
            errors.append("Нельзя отметить товар проданным при активной брони")
    if errors:
        csrf_token = generate_csrf_token(request)
        return request.app.state.templates.TemplateResponse(
            "catalog/form.html",
            {
                "request": request,
                "current_user": user,
                "active_page": "catalog",
                "csrf_token": csrf_token,
                "item": item,
                "errors": errors,
            },
            status_code=400,
        )

    # Новую картинку сохраняем до commit; старую удаляем только после успешной записи.
    old_image_path = item.path
    new_image_path = None
    if image and image.filename:
        try:
            rel_path = await save_upload(image)
            new_image_path = rel_path
            item.path = rel_path
        except HTTPException as e:
            csrf_token = generate_csrf_token(request)
            return request.app.state.templates.TemplateResponse(
                "catalog/form.html",
                {
                    "request": request,
                    "current_user": user,
                    "active_page": "catalog",
                    "csrf_token": csrf_token,
                    "item": item,
                    "errors": [e.detail],
                },
                status_code=400,
            )

    item.name = name
    item.size = size
    item.price = price
    item.type = type
    item.is_sold = (is_sold == "1")
    item.has_rhinestones = (has_rhinestones == "1")
    try:
        db.commit()
    except Exception:
        db.rollback()
        if new_image_path:
            delete_file(new_image_path)
        raise
    if new_image_path and old_image_path:
        delete_file(old_image_path)

    return RedirectResponse(url="/admin/catalog", status_code=303)


@router.post("/{item_id}/delete")
async def catalog_delete(
    request: Request,
    item_id: int,
    csrf_token: str = Form(...),
    db: Session = Depends(get_db),
):
    """Удаление товара."""
    user = get_current_user(request, db)
    if user is None:
        return RedirectResponse(url="/login", status_code=303)

    if not verify_csrf_token(request, csrf_token):
        raise HTTPException(status_code=403, detail="Ошибка CSRF")

    item = db.query(Catalog).filter(Catalog.id == item_id).first()
    if item is None:
        raise HTTPException(status_code=404, detail="Товар не найден")
    item = lock_catalog_item(db, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Товар не найден")

    has_sales = db.query(Sale.id).filter(Sale.catalog_id == item_id).first()
    has_bookings = db.query(Booking.id).filter(Booking.catalog_id == item_id).first()
    if has_sales or has_bookings:
        raise HTTPException(
            status_code=409,
            detail="Нельзя удалить товар с историей продаж или бронирований",
        )

    image_path = item.path
    db.delete(item)
    try:
        db.commit()
    except Exception:
        db.rollback()
        raise
    if image_path:
        delete_file(image_path)

    return RedirectResponse(url="/admin/catalog", status_code=303)
