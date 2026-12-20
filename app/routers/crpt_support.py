"""
app/routers/crpt_support.py — Раздел «Работа с ТП Честного Знака» (ТП ЧЗ).

Маршруты:
  GET  /crpt-support                    — список кейсов + фильтры
  GET  /crpt-support/<sr>               — детали кейса, лента переписки
  GET  /crpt-support/create             — форма нового обращения
  POST /crpt-support/create             — создание (отправка письма в ЦРПТ)
  POST /crpt-support/<sr>/clarification — отправка уточнения (снимает паузу)
  POST /crpt-support/<sr>/resume        — возобновить отсчёт вручную
  POST /api/crpt/webhook/email          — ручной тест парсинга (.eml в теле)
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session, joinedload

from app.database import get_db
from app.logging_config import get_logger
from app.models import CrptCaseStatus, CrptEmail, CrptSupportCase, User, UserRole
from app.security import get_current_user
from app.services import crpt_email_service
from app.utils.work_hours import (
    get_auto_close_remaining,
    get_remaining_work_hours,
    is_overdue,
    now_msk,
    progress_percent,
)

logger = get_logger("crpt_support")

router = APIRouter(tags=["crpt-support"])
templates = Jinja2Templates(directory="app/templates")
# Фильтр для ленты переписки: автоочистка HTML/base64 в телах писем
templates.env.filters["crpt_display_body"] = crpt_email_service.display_body

UPLOAD_DIR = Path("app/static/uploads/crpt")
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)


def require_admin(current_user: User = Depends(get_current_user)) -> User:
    """Доступ только для активной роли admin (см. также app/routers/admin.py)."""
    if current_user.role != UserRole.admin:
        raise HTTPException(status_code=403, detail="Доступ только для администраторов")
    if not current_user.is_active:
        raise HTTPException(status_code=403, detail="Аккаунт деактивирован")
    return current_user


# ──────────────────────────────────────────────
# Вспомогательные функции
# ──────────────────────────────────────────────
def _case_viewmodel(case: CrptSupportCase) -> dict:
    """Данные кейса + рассчитанные регламенты для шаблона."""
    remaining = get_remaining_work_hours(case)
    case.remaining_work_hours = remaining
    return {
        "case": case,
        "remaining_hours": remaining,
        "progress": progress_percent(case),
        "auto_close_remaining_h": get_auto_close_remaining(case),
        "overdue": is_overdue(case),
        "attachments": _load_attachments(case),
    }


def _preview_attachments_html(files: list) -> str:
    """HTML превью вложений (картинки inline, прочие — плашкой)."""
    import base64 as b64
    from pathlib import Path

    parts = []
    for f in files or []:
        p = Path(f) if not isinstance(f, tuple) else None
        name, data = (p.name, p.read_bytes()) if p else f
        suffix = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        size = len(data)
        if suffix in ("png", "jpg", "jpeg", "gif", "webp") and size < 3_000_000:
            uri = f"data:image/{'jpeg' if suffix in ('jpg','jpeg') else suffix};base64," + b64.b64encode(data).decode()
            parts.append(
                f'<div class="mb-2"><img src="{uri}" alt="{name}" '
                f'style="max-width:100%;max-height:320px;border-radius:8px;border:1px solid var(--brand-surface-light);">'
                f'<div style="font-size:.75rem;color:var(--brand-text-muted);" class="mt-1">{name} · {size//1024} КБ</div></div>'
            )
        else:
            parts.append(
                f'<span class="badge bg-secondary me-1 mono" title="{size} байт">'
                f'<i class="bi bi-paperclip me-1"></i>{name}</span>'
            )
    return "".join(parts)


def _load_attachments(case: CrptSupportCase) -> list[dict]:
    try:
        return json.loads(case.attachments_json or "[]")
    except (TypeError, ValueError):
        return []


def _get_case_by_sr(db: Session, sr_number: str) -> CrptSupportCase:
    case = (
        db.query(CrptSupportCase)
        .options(joinedload(CrptSupportCase.emails), joinedload(CrptSupportCase.created_by))
        .filter(CrptSupportCase.sr_number == sr_number.upper())
        .first()
    )
    if case is None:
        raise HTTPException(status_code=404, detail=f"Кейс {sr_number} не найден")
    return case


async def _save_uploads(files: list[UploadFile]) -> list:
    """Сохранить загрузки на диск, вернуть список путей для вложений письма."""
    saved = []
    for f in files or []:
        if not f.filename:
            continue
        dest = UPLOAD_DIR / f.filename
        dest.write_bytes(await f.read())
        saved.append(dest)
    return saved


# ──────────────────────────────────────────────
# GET /crpt-support — список
# ──────────────────────────────────────────────
@router.get("/crpt-support", response_class=HTMLResponse)
def crpt_case_list(
    request: Request,
    status: str = Query(default="", description="Фильтр по статусу"),
    overdue: str = Query(default="", description="1 — только просроченные"),
    needs_action: str = Query(default="", description="1 — требуют уточнения"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    query = db.query(CrptSupportCase)
    if status:
        query = query.filter(CrptSupportCase.status == status)

    cases = query.order_by(CrptSupportCase.created_at.desc()).all()

    rows = []
    attention = []  # «Требуют действия»: автозакрытие < 24ч либо просрочка
    for case in cases:
        vm = _case_viewmodel(case)
        ac = vm["auto_close_remaining_h"]
        if vm["overdue"]:
            vm["status_display"] = "OVERDUE"
        if ac is not None and ac < 24:
            attention.append(vm)
        elif vm["overdue"]:
            attention.append(vm)
        if overdue == "1" and not vm["overdue"]:
            continue
        if needs_action == "1" and case.status != CrptCaseStatus.WAITING_CLARIFICATION:
            continue
        rows.append(vm)

    db.commit()  # сохраняем пересчитанный remaining_work_hours

    return templates.TemplateResponse("crpt_support/list.html", {
        "request": request,
        "user": current_user,
        "rows": rows,
        "attention": attention,
        "all_statuses": [s.value for s in CrptCaseStatus],
        "filter_status": status,
        "filter_overdue": overdue,
        "filter_needs_action": needs_action,
    })


# ──────────────────────────────────────────────
# GET /crpt-support/create — форма
# ──────────────────────────────────────────────
@router.get("/crpt-support/create", response_class=HTMLResponse)
def crpt_case_create_form(
    request: Request,
    current_user: User = Depends(get_current_user),
):
    from app import config
    return templates.TemplateResponse("crpt_support/create.html", {
        "request": request,
        "user": current_user,
        "enterprise_defaults": config.ENTERPRISE_DEFAULTS,
    })


# ──────────────────────────────────────────────
# POST /crpt-support/create — создание кейса + отправка письма
# ──────────────────────────────────────────────
@router.post("/crpt-support/create")
async def crpt_case_create(
    subject: str = Form(...),
    body: str = Form(...),
    enterprise: str = Form(default=""),
    inn: str = Form(default=""),
    gtin: str = Form(default=""),
    error_code: str = Form(default=""),
    doc_id: str = Form(default=""),
    api_error_object: str = Form(default=""),
    related_internal_ticket_id: str = Form(default=""),
    files: list[UploadFile] = File(default=[]),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    saved_files = await _save_uploads(files)
    rel_id = int(related_internal_ticket_id) if related_internal_ticket_id.strip().isdigit() else None

    try:
        case = crpt_email_service.create_crpt_ticket(
            db=db,
            subject=subject.strip(),
            body=body.strip(),
            enterprise=enterprise.strip() or None,
            inn=inn.strip() or None,
            files=saved_files,
            gtin=gtin.strip() or None,
            error_code=error_code.strip() or None,
            doc_id=doc_id.strip() or None,
            api_error_object=api_error_object.strip() or None,
            related_internal_ticket_id=rel_id,
            created_by_id=current_user.id,
        )
    except Exception as exc:
        logger.exception("Не удалось создать кейс ТП ЧЗ")
        raise HTTPException(status_code=500, detail=f"Ошибка отправки письма в ТП ЦРПТ: {exc}")

    # До присвоения SR номера ссылка ведёт на create-form с уведомлением
    return RedirectResponse(url="/crpt-support?created=1", status_code=303)


# ──────────────────────────────────────────────
# Предпросмотр письма в ТП ЧЗ (до отправки)
# ──────────────────────────────────────────────

_PREVIEW_TTL_SEC = 30 * 60  # state живёт 30 минут
# Байты вложений между шагами «предпросмотр → отправка» (кратковременно, в памяти)
_PREVIEW_MEMORY: dict[str, dict] = {}


def _preview_state_save(request: Request, form: dict, files: list) -> None:
    """Сохранить состояние формы предпросмотра в подписанном cookie.

    SessionMiddleware в приложении не подключён, поэтому вместо request.session
    используется httponly-cookie с HMAC-подписью (SECRET_KEY из app.security).
    Вложения хранятся в памяти процесса (кратковременно, до отправки).
    """
    import base64
    import json as _json
    import time

    from app.security import SECRET_KEY
    from jose import jwt

    payload = {
        "form": form,
        "exp": int(time.time()) + _PREVIEW_TTL_SEC,
    }
    token = jwt.encode(payload, SECRET_KEY, algorithm="HS256")
    _PREVIEW_MEMORY[base64.b16encode(token.encode()).decode()] = {"files": files}
    request.state.preview_cookie = ("crpt_preview", token)


def _preview_state_load(request: Request) -> Optional[dict]:
    """Прочитать и проверить state предпросмотра; None если нет/протух."""
    import base64

    from app.security import SECRET_KEY
    from jose import JWTError, jwt

    token = request.cookies.get("crpt_preview")
    if not token:
        return None
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=["HS256"])
    except JWTError:
        return None
    entry = _PREVIEW_MEMORY.pop(base64.b16encode(token.encode()).decode(), None)
    if entry is None:
        return None
    payload["files"] = entry["files"]
    return payload


@router.post("/crpt-support/preview", response_class=HTMLResponse)
async def crpt_email_preview(
    request: Request,
    subject: str = Form(...),
    body: str = Form(...),
    enterprise: str = Form(default=""),
    inn: str = Form(default=""),
    gtin: str = Form(default=""),
    error_code: str = Form(default=""),
    doc_id: str = Form(default=""),
    api_error_object: str = Form(default=""),
    related_internal_ticket_id: str = Form(default=""),
    files: list[UploadFile] = File(default=[]),
    current_user: User = Depends(get_current_user),
):
    """Собрать письмо и показать предпросмотр БЕЗ отправки. Текст можно отредактировать."""
    persisted = crpt_email_service.persist_uploads(files)
    form = {
        "subject": subject.strip(),
        "body": body.strip(),
        "enterprise": enterprise.strip(),
        "inn": inn.strip(),
        "gtin": gtin.strip(),
        "error_code": error_code.strip(),
        "doc_id": doc_id.strip(),
        "api_error_object": api_error_object.strip(),
        "related_internal_ticket_id": related_internal_ticket_id.strip(),
    }
    preview = crpt_email_service.build_new_email_preview(
        subject=form["subject"],
        body=form["body"],
        enterprise=form["enterprise"] or None,
        inn=form["inn"] or None,
        files=persisted,
    )
    _preview_state_save(request, form, persisted)
    response = templates.TemplateResponse("crpt_support/preview.html", {
        "request": request,
        "user": current_user,
        "preview": preview,
        "attachments_html": _preview_attachments_html(persisted),
        "form": form,
    })
    cookie = getattr(request.state, "preview_cookie", None)
    if cookie:
        response.set_cookie(cookie[0], cookie[1], max_age=_PREVIEW_TTL_SEC,
                            httponly=True, samesite="lax")
    return response


@router.post("/crpt-support/preview/send")
async def crpt_email_preview_send(
    request: Request,
    subject: str = Form(...),
    body: str = Form(...),              # полный текст письма (правится на шаге предпросмотра)
    body_edit: str = Form(default=""),  # либо только текст проблемы — шапку соберёт build_email_body
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Отправить письмо после просмотра/редактирования текста на шаге предпросмотра.

    Отправляется именно тот текст, который пользователь видел/правил в предпросмотре:
      • если заполнено полное тело (body) — уходит как есть;
      • иначе из body_edit заново собирается письмо со стандартной шапкой.
    """
    from app import config

    state = _preview_state_load(request)
    if not state:
        raise HTTPException(status_code=400,
                            detail="Данные предпросмотра не найдены или устарели — начните с формы обращения")
    form = state["form"]
    rel_id = int(form["related_internal_ticket_id"]) if form["related_internal_ticket_id"].isdigit() else None

    enterprise = form["enterprise"] or None
    inn = form["inn"] or None
    full_body = body.strip()
    if not full_body:
        full_body = crpt_email_service.build_email_body(
            enterprise or config.ENTERPRISE_DEFAULTS["enterprise_name"],
            inn or config.ENTERPRISE_DEFAULTS["inn"],
            body_edit.strip(),
        )

    try:
        case = crpt_email_service.create_crpt_ticket_raw_body(
            db=db,
            subject=subject.strip(),
            full_body=full_body,  # отредактированный пользователем текст уходит без изменений
            enterprise=enterprise,
            inn=inn,
            files=state["files"],
            gtin=form["gtin"] or None,
            error_code=form["error_code"] or None,
            doc_id=form["doc_id"] or None,
            api_error_object=form["api_error_object"] or None,
            related_internal_ticket_id=rel_id,
            created_by_id=current_user.id,
        )
    except Exception as exc:
        logger.exception("Не удалось создать кейс ТП ЧЗ (после предпросмотра)")
        raise HTTPException(status_code=500, detail=f"Ошибка отправки письма в ТП ЦРПТ: {exc}")

    target = f"/crpt-support/{case.sr_number}" if case.sr_number else "/crpt-support?created=1"
    response = RedirectResponse(url=target, status_code=303)
    response.delete_cookie("crpt_preview")
    return response


# ──────────────────────────────────────────────
# Управление статусами (admin): смена статуса и переоткрытие
# ──────────────────────────────────────────────
@router.post("/crpt-support/{sr_number}/status")
def crpt_case_set_status(
    sr_number: str,
    status: str = Form(...),
    reason: str = Form(default=""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """Сменить статус обращения вручную (только admin).

    Переоткрытие (RESOLVED/CLOSED -> IN_PROGRESS) без письма-возражения —
    просто возвращает кейс в работу с продлением дедлайна.
    """
    try:
        new_status = CrptCaseStatus(status.strip().upper())
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Неизвестный статус: {status!r}")
    case = _get_case_by_sr(db, sr_number)
    message = crpt_email_service.set_case_status(db, case, new_status, reason=reason.strip() or None)
    return RedirectResponse(url=f"/crpt-support/{case.sr_number}?msg={quote(message)}", status_code=303)


@router.get("/crpt-support/{sr_number}/reopen", response_class=HTMLResponse)
def crpt_case_reopen_form(
    sr_number: str,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """Предпросмотр письма-возражения перед переоткрытием (текст можно отредактировать)."""
    case = _get_case_by_sr(db, sr_number)
    if case.status not in (CrptCaseStatus.RESOLVED, CrptCaseStatus.CLOSED):
        raise HTTPException(status_code=400,
                            detail="Переоткрыть можно только решённое или закрытое обращение")
    preview = crpt_email_service.build_reopen_email_preview(case, reason="")
    return templates.TemplateResponse("crpt_support/reopen.html", {
        "request": request,
        "user": current_user,
        "case": case,
        "preview": preview,
    })


@router.post("/crpt-support/{sr_number}/reopen")
async def crpt_case_reopen(
    sr_number: str,
    reason: str = Form(...),
    subject: str = Form(default=""),
    body: str = Form(default=""),
    send_email: str = Form(default="1"),
    files: list[UploadFile] = File(default=[]),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """Переоткрыть обращение: решение ТП ЦРПТ не устраивает.

    Отправляет в ТП ЧЗ письмо-возражение (текст — отредактированный вариант
    предпросмотра) и возвращает кейс в IN_PROGRESS с продлением регламента.
    """
    case = _get_case_by_sr(db, sr_number)
    if case.status not in (CrptCaseStatus.RESOLVED, CrptCaseStatus.CLOSED):
        raise HTTPException(status_code=400,
                            detail=f"Кейс в статусе «{case.status.value}» — переоткрытие недоступно")
    if not reason.strip():
        raise HTTPException(status_code=400, detail="Укажите причину переоткрытия")

    persisted = crpt_email_service.persist_uploads(files)
    result = crpt_email_service.reopen_with_objection(
        db=db,
        case=case,
        reason=reason.strip(),
        files=persisted,
        send_email=send_email == "1",
        custom_body=body,
        custom_subject=subject,
    )
    msg = "Обращение переоткрыто"
    msg += ", письмо-возражение отправлено в ТП ЦРПТ" if result["email_sent"] else " (письмо НЕ отправлено: SMTP не настроен или отправка отменена)"
    target = f"/crpt-support/{case.sr_number or case.id}?msg={quote(msg)}"
    return RedirectResponse(url=target, status_code=303)


# ──────────────────────────────────────────────
# GET /crpt-support/<sr> — детали + лента переписки
# ──────────────────────────────────────────────
@router.get("/crpt-support/{sr_number}", response_class=HTMLResponse)
def crpt_case_detail(
    sr_number: str,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    case = _get_case_by_sr(db, sr_number)
    vm = _case_viewmodel(case)

    timeline: list[CrptEmail] = sorted(case.emails, key=lambda e: e.received_at)

    # «Исцеление» старых записей: если в ленте сохранился сырой HTML/base64
    # (письма, принятые до фикса парсинга) — очищаем и сохраняем обратно.
    healed = False
    for m in timeline:
        cleaned, was_html = crpt_email_service.normalize_body(m.body_text or "")
        if was_html and cleaned and cleaned != (m.body_text or ""):
            m.body_text = cleaned[:8000]
            m.body_is_html = True
            healed = True
    if healed:
        db.commit()

    return templates.TemplateResponse("crpt_support/detail.html", {
        "request": request,
        "user": current_user,
        **vm,
        "timeline": timeline,
        "all_statuses": [s.value for s in CrptCaseStatus],
    })


# ──────────────────────────────────────────────
# POST /crpt-support/<sr>/clarification — отправить уточнение
# ──────────────────────────────────────────────
@router.post("/crpt-support/{sr_number}/clarification")
async def crpt_case_clarification(
    sr_number: str,
    body: str = Form(...),
    url: str = Form(default=""),
    api_request: str = Form(default=""),
    files: list[UploadFile] = File(default=[]),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Отправляет уточняющую информацию в ТП ЦРПТ и снимает паузу таймера:
      WAITING_CLARIFICATION -> IN_PROGRESS, resumed_at = now.
    В письме указываем URL запроса, тело API-запроса, прикладываем скриншоты.
    """
    case = _get_case_by_sr(db, sr_number)

    parts = [f"По обращению {case.sr_number} направляю уточняющую информацию:\n"]
    if url.strip():
        parts.append(f"URL запроса: {url.strip()}\n")
    if api_request.strip():
        parts.append(f"Тело API-запроса:\n{api_request.strip()}\n")
    parts.append(body.strip())
    full_body = "".join(parts)

    last_in = (
        db.query(CrptEmail)
        .filter(CrptEmail.case_id == case.id, CrptEmail.direction == CrptEmail.DIRECTION_IN)
        .order_by(CrptEmail.received_at.desc())
        .first()
    )

    saved_files = await _save_uploads(files)
    result = crpt_email_service.send_crpt_email(
        subject=f"{case.sr_number}. Уточняющая информация ({case.enterprise_name})",
        body=full_body,
        files=saved_files,
        in_reply_to=(last_in.message_id or case.email_thread_id) if last_in else case.email_thread_id,
    )

    out_mail = CrptEmail(
        case_id=case.id,
        direction=CrptEmail.DIRECTION_OUT,
        message_id=result.get("message_id") or None,
        from_addr=case_enterprise_email(),
        to_addr="support@crpt.ru",
        subject=f"{case.sr_number}. Уточняющая информация",
        body_text=full_body,
        event_type="clarification_sent",
        received_at=now_msk(),
    )
    db.add(out_mail)

    # Снимаем паузу
    if case.status == CrptCaseStatus.WAITING_CLARIFICATION:
        case.status = CrptCaseStatus.IN_PROGRESS
        case.resumed_at = now_msk()
        case.paused_at = None
        # Продлеваем дедлайн на время паузы (в рабочих часах оно не тикало)
    db.commit()

    logger.info("Кейс %s: отправлено уточнение, пауза снята", case.sr_number)
    return RedirectResponse(url=f"/crpt-support/{case.sr_number}?clarified=1", status_code=303)


def case_enterprise_email() -> str:
    from app import config
    return config.MARKIROVKA_EMAIL


# ──────────────────────────────────────────────
# POST /crpt-support/<sr>/resume — возобновить вручную
# ──────────────────────────────────────────────
@router.post("/crpt-support/{sr_number}/resume")
def crpt_case_resume(
    sr_number: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    case = _get_case_by_sr(db, sr_number)
    if case.status not in (CrptCaseStatus.WAITING_CLARIFICATION, CrptCaseStatus.OVERDUE):
        raise HTTPException(status_code=400, detail="Кейс не приостановлен")
    case.status = CrptCaseStatus.IN_PROGRESS
    case.resumed_at = now_msk()
    case.paused_at = None
    db.commit()
    return RedirectResponse(url=f"/crpt-support/{case.sr_number}", status_code=303)


# ──────────────────────────────────────────────
# POST /api/crpt/webhook/email — ручной тест парсинга
# ──────────────────────────────────────────────
@router.post("/api/crpt/webhook/email", response_class=JSONResponse)
async def crpt_webhook_email(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Принимает сырое письмо (.eml) как body и прогоняет через парсер ТП ЧЗ.
    Использование: curl -u ... --data-binary @sample.eml localhost:8000/api/crpt/webhook/email
    """
    raw = await request.body()
    if not raw:
        raise HTTPException(status_code=400, detail="Пустое тело запроса (ожидается .eml)")
    try:
        outcome = crpt_email_service.parse_raw_email_for_test(db, raw)
    except Exception as exc:
        logger.exception("Webhook парсинга письма")
        raise HTTPException(status_code=500, detail=str(exc))
    return JSONResponse(content={"ok": True, **outcome})


# ──────────────────────────────────────────────
# POST /api/crpt/parse-inbox — запустить IMAP-обход вручную
# ──────────────────────────────────────────────
@router.post("/api/crpt/parse-inbox", response_class=JSONResponse)
def crpt_parse_inbox_now(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    count = crpt_email_service.fetch_and_process_inbox(db)
    return JSONResponse(content={"ok": True, "processed": count})
