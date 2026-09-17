"""
Admin paneli — kullanıcı CRUD + bölüm yetkilendirme.

Sekmeler:
  1. Kullanıcılar:   yeni kullanıcı oluştur, listele, aktif/pasif yap
  2. Yetkilendirme:  bir kullanıcıya bölüm atama (çoka çok)

Tüm değişiklikler audit_log'a yazılır.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal

import pandas as pd
import streamlit as st
from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import aliased, selectinload

from db.connection import get_session
from db.models import (
    AuditLog,
    ClosedWeek,
    Color,
    CountDetail,
    CountSubmission,
    Department,
    LateUserWindowOverride,
    LateWindowOverride,
    ManualSiteAggregate,
    ProductionSite,
    SiteContainerRatio,
    SiteCountConfig,
    SiteTonnageTarget,
    SubmissionSchedule,
    User,
    UserDepartment,
)
from config.settings import get_settings
from utils.auth import hash_password, require_admin, restore_session_from_query
from utils.cached_queries import (
    clear_cached_queries,
    get_active_department_count,
    get_all_weeks_excel_bytes,
    get_all_weeks_export_rows,
    get_manual_site_aggregates,
    get_week_excel_bytes,
    get_week_export_rows,
)
from utils.site_targets import (
    all_target_effective_weeks,
    create_new_period as create_target_period,
    delete_target as delete_site_target,
    get_all_site_labels,
    get_targets_by_week_site,
    latest_targets_by_site,
    list_all_targets,
)
from utils.site_count_config import (
    get_count_fields_config,
    upsert_count_fields_config,
)
from utils.site_container_ratio import (
    compute_full_from_tonnage,
    get_ratios_all,
    upsert_ratio,
)
from utils.performance import page_timer
from utils.ui import (
    flush_pending_toasts,
    inject_css,
    page_header,
    queue_toast,
    render_sidebar_user,
)
from utils.week import (
    DEFAULT_SCHEDULE,
    current_week_iso,
    format_week_human,
    format_schedule_human,
    load_schedule,
    now_tr,
    week_iso_from_date,
    weekday_name_tr,
)


inject_css()
restore_session_from_query()
flush_pending_toasts()
timer = page_timer("admin")

# ---------------------------------------------------------------------------
# Yetki kontrolü — sadece adminler
# ---------------------------------------------------------------------------
with get_session() as _s:
    current_admin = require_admin(_s)
admin_id = current_admin.id
admin_username = current_admin.username
render_sidebar_user(current_admin.full_name, current_admin.role)


def _role_label(role: str) -> str:
    return "Yönetici" if role == "admin" else "Kullanıcı"


def _user_label(user: User) -> str:
    status = "Aktif" if user.is_active else "Pasif"
    return f"{user.username} — {user.full_name} ({_role_label(user.role)}, {status})"

page_header(
    title="Admin Paneli",
    subtitle=f"Giriş yapan yönetici: {admin_username}",
    )

# Test Sıfırlama sekmesi her zaman görünür — destructive aksiyon iki onaylı
# (ONAYLIYORUM yazma + checkbox), bu yüzden ayrıca env-gate'e ihtiyacımız yok.
_settings = get_settings()

# st.tabs Streamlit reruns sonrası ilk sekmeye dönüyor; selectbox/form
# etkileşimleri kullanıcıyı her seferinde Kullanıcılar sekmesine atıyordu.
# session_state'e bağlı bir radio ile sticky bir sekme yapısı kuruyoruz.
_TAB_KEYS = [
    ("users",        "Kullanıcılar"),
    ("perms",        "Yetkilendirme"),
    ("departments",  "Bölümler"),
    ("colors",       "Renkler"),
    ("targets",      "Tonaj Hedefleri"),
    ("tonaj_upload", "Tonaj Yükle"),
    ("count_fields", "Sayım Alanları"),
    ("schedule",     "Sayım Takvimi"),
    ("late",         "Geç Giriş"),
    ("closed",       "Sayım Kapat"),
    ("manual",       "Geçmiş Veri"),
    ("override",     "Sayım Düzeltme"),
    ("excel",        "Excel İndir"),
    ("audit",        "İşlem Geçmişi"),
    ("test_reset",   "⚠ Test Sıfırlama"),
]
_TAB_LABELS = [label for _, label in _TAB_KEYS]
_active_label = st.radio(
    "Sekme",
    _TAB_LABELS,
    horizontal=True,
    label_visibility="collapsed",
    key="admin_tab",
)
_active_key = next(k for k, label in _TAB_KEYS if label == _active_label)


def _is_active(key: str) -> bool:
    return _active_key == key


def _recent_week_options(count: int = 12) -> list[str]:
    """Return current and previous ISO weeks for admin workflows."""
    today = now_tr().date()
    weeks: list[str] = []
    for offset in range(count):
        week = week_iso_from_date(today - timedelta(days=offset * 7))
        if week not in weeks:
            weeks.append(week)
    return weeks


def _merge_week_options(*groups: list[str]) -> list[str]:
    weeks: list[str] = []
    for group in groups:
        for week in group:
            if week not in weeks:
                weeks.append(week)
    return weeks


def _valid_hex_code(value: str) -> bool:
    if not value:
        return True
    if len(value) != 7 or not value.startswith("#"):
        return False
    return all(char in "0123456789abcdefABCDEF" for char in value[1:])


# ---------------------------------------------------------------------------
# TAB 1 — KULLANICILAR
# ---------------------------------------------------------------------------
if _is_active("users"):
    st.subheader("Yeni Kullanıcı Oluştur")

    with st.form("create_user_form", clear_on_submit=True):
        col1, col2 = st.columns(2)
        with col1:
            new_username = st.text_input("Kullanıcı adı")
            new_full_name = st.text_input("Ad Soyad")
        with col2:
            new_password = st.text_input("Geçici şifre", type="password")
            new_role = st.selectbox("Rol", ["user", "admin"], index=0,
                                     format_func=lambda r: "Kullanıcı" if r == "user" else "Yönetici")
        new_email = st.text_input("E-posta (opsiyonel)")
        create_clicked = st.form_submit_button("Oluştur", use_container_width=True)

    if create_clicked:
        if not new_username or not new_full_name or not new_password:
            st.error("Kullanıcı adı, ad soyad ve şifre zorunlu.")
        elif len(new_password) < 6:
            st.error("Şifre en az 6 karakter olmalı.")
        else:
            try:
                with get_session() as s:
                    existing = s.execute(
                        select(User).where(User.username == new_username.strip())
                    ).scalar_one_or_none()
                    if existing is not None:
                        st.error(f"'{new_username}' kullanıcı adı zaten alınmış.")
                    else:
                        u = User(
                            username=new_username.strip(),
                            password_hash=hash_password(new_password),
                            full_name=new_full_name.strip(),
                            email=(new_email.strip() or None),
                            role=new_role,
                            is_active=True,
                        )
                        s.add(u)
                        s.flush()  # u.id'i al
                        s.add(AuditLog(
                            user_id=admin_id,
                            action="user_create",
                            entity_type="user",
                            entity_id=u.id,
                            new_value={
                                "username": u.username,
                                "full_name": u.full_name,
                                "role": u.role,
                            },
                        ))
                        clear_cached_queries()
                        queue_toast(f"'{new_username}' oluşturuldu.", icon="✅")
            except Exception as exc:
                st.error(f"Hata: {exc}")

    st.divider()
    st.subheader("Kullanıcı Düzenle / Şifre Sıfırla")
    st.caption("Kullanıcılar fiziksel olarak silinmez; geçmiş sayım kayıtları bozulmasın diye pasif hale getirilir.")

    with get_session() as s:
        editable_users = list(s.execute(
            select(User).order_by(User.username)
        ).scalars())

    if not editable_users:
        st.info("Düzenlenecek kullanıcı yok.")
    else:
        selected_user_id = st.selectbox(
            "Düzenlenecek kullanıcı",
            [u.id for u in editable_users],
            format_func=lambda user_id: _user_label(next(u for u in editable_users if u.id == user_id)),
            key="edit_user_select",
        )
        selected_user = next(u for u in editable_users if u.id == selected_user_id)

        user_form_key = f"edit_user_{selected_user_id}"
        with st.form(f"edit_user_form_{selected_user_id}"):
            col1, col2 = st.columns(2)
            with col1:
                edit_username = st.text_input(
                    "Kullanıcı adı",
                    value=selected_user.username,
                    key=f"{user_form_key}_username",
                )
                edit_full_name = st.text_input(
                    "Ad Soyad",
                    value=selected_user.full_name,
                    key=f"{user_form_key}_full_name",
                )
                edit_email = st.text_input(
                    "E-posta (opsiyonel)",
                    value=selected_user.email or "",
                    key=f"{user_form_key}_email",
                )
            with col2:
                edit_role = st.selectbox(
                    "Rol",
                    ["user", "admin"],
                    index=0 if selected_user.role == "user" else 1,
                    format_func=_role_label,
                    key=f"{user_form_key}_role",
                )
                edit_is_active = st.checkbox(
                    "Aktif",
                    value=selected_user.is_active,
                    key=f"{user_form_key}_active",
                )
                edit_password = st.text_input(
                    "Yeni şifre (boş bırakırsan değişmez)",
                    type="password",
                    key=f"{user_form_key}_password",
                )

            update_clicked = st.form_submit_button("Kullanıcıyı Güncelle", use_container_width=True)

        if update_clicked:
            clean_username = edit_username.strip()
            clean_full_name = edit_full_name.strip()
            clean_email = edit_email.strip() or None

            if not clean_username or not clean_full_name:
                st.error("Kullanıcı adı ve ad soyad zorunlu.")
            elif edit_password and len(edit_password) < 6:
                st.error("Yeni şifre en az 6 karakter olmalı.")
            elif selected_user_id == admin_id and (not edit_is_active or edit_role != "admin"):
                st.error("Kendi yönetici hesabınızı pasifleştiremez veya kullanıcı rolüne düşüremezsiniz.")
            else:
                update_ok = False
                update_error: str | None = None
                updated_username = clean_username
                try:
                    with get_session() as s:
                        target = s.get(User, selected_user_id)
                        username_taken = s.execute(
                            select(User).where(
                                User.username == clean_username,
                                User.id != selected_user_id,
                            )
                        ).scalar_one_or_none()

                        if username_taken is not None:
                            update_error = f"'{clean_username}' kullanıcı adı zaten alınmış."
                        else:
                            old_value = {
                                "username": target.username,
                                "full_name": target.full_name,
                                "email": target.email,
                                "role": target.role,
                                "is_active": target.is_active,
                            }

                            target.username = clean_username
                            target.full_name = clean_full_name
                            target.email = clean_email
                            target.role = edit_role
                            target.is_active = edit_is_active

                            new_value = {
                                "username": target.username,
                                "full_name": target.full_name,
                                "email": target.email,
                                "role": target.role,
                                "is_active": target.is_active,
                            }

                            s.add(AuditLog(
                                user_id=admin_id,
                                action="user_update",
                                entity_type="user",
                                entity_id=target.id,
                                old_value=old_value,
                                new_value=new_value,
                            ))

                            if edit_password:
                                target.password_hash = hash_password(edit_password)
                                s.add(AuditLog(
                                    user_id=admin_id,
                                    action="user_password_reset",
                                    entity_type="user",
                                    entity_id=target.id,
                                    old_value=None,
                                    new_value={"username": target.username},
                                ))

                            updated_username = target.username
                            update_ok = True
                except Exception as exc:
                    update_error = f"Hata: {exc}"

                if update_ok:
                    clear_cached_queries()
                    if selected_user_id == admin_id:
                        st.session_state["username"] = updated_username
                        st.session_state["role"] = edit_role
                        st.session_state["full_name"] = clean_full_name
                    # Clear cached widget state for this user's edit form
                    # so Streamlit picks up the new DB values on the next
                    # render (otherwise session_state shadows `value=`).
                    for stale_key in (
                        f"{user_form_key}_username",
                        f"{user_form_key}_full_name",
                        f"{user_form_key}_email",
                        f"{user_form_key}_role",
                        f"{user_form_key}_active",
                        f"{user_form_key}_password",
                    ):
                        st.session_state.pop(stale_key, None)
                    queue_toast(f"'{updated_username}' güncellendi.", icon="✅")
                    st.rerun()
                elif update_error:
                    st.error(update_error)


# ---------------------------------------------------------------------------
# TAB 6 — RENKLER
# ---------------------------------------------------------------------------
if _is_active("colors"):
    st.subheader("Renk Yönetimi")
    st.caption("Renkler fiziksel olarak silinmez; geçmiş sayımlar bozulmasın diye pasif hale getirilir.")

    with get_session() as s:
        colors = list(s.execute(
            select(Color).order_by(Color.sort_order, Color.id)
        ).scalars())

    st.markdown("#### Yeni Renk Ekle")
    with st.form("create_color_form", clear_on_submit=True):
        col_name, col_hex, col_sort = st.columns([2, 1, 1])
        color_name = col_name.text_input("Renk Adı")
        color_hex = col_hex.text_input("Hex Kod", placeholder="#1f77b4")
        color_sort = col_sort.number_input("Sıra", min_value=0, value=0, step=1)
        create_color_clicked = st.form_submit_button("Renk Ekle", use_container_width=True)

    if create_color_clicked:
        clean_name = color_name.strip()
        clean_hex = color_hex.strip() or None
        if not clean_name:
            st.error("Renk adı zorunlu.")
        elif clean_hex and not _valid_hex_code(clean_hex):
            st.error("Hex kod #RRGGBB formatında olmalı.")
        else:
            try:
                with get_session() as s:
                    existing = s.execute(
                        select(Color).where(Color.name == clean_name)
                    ).scalar_one_or_none()
                    if existing is not None:
                        st.error("Bu renk adı zaten var.")
                    else:
                        color = Color(
                            name=clean_name,
                            hex_code=clean_hex,
                            sort_order=int(color_sort),
                            is_active=True,
                        )
                        s.add(color)
                        s.flush()
                        s.add(AuditLog(
                            user_id=admin_id,
                            action="color_create",
                            entity_type="color",
                            entity_id=color.id,
                            new_value={
                                "name": color.name,
                                "hex_code": color.hex_code,
                                "sort_order": color.sort_order,
                                "is_active": color.is_active,
                            },
                        ))
                clear_cached_queries()
                queue_toast(f"'{clean_name}' rengi eklendi.", icon="✅")
                st.rerun()
            except Exception as exc:
                st.error(f"Hata: {exc}")

    st.divider()
    st.markdown("#### Renk Düzenle / Pasifleştir")

    if not colors:
        st.info("Düzenlenecek renk yok.")
    else:
        color_options = {
            f"{color.sort_order} — {color.name} ({'Aktif' if color.is_active else 'Pasif'})": color.id
            for color in colors
        }
        selected_color_label = st.selectbox("Düzenlenecek renk", list(color_options.keys()))
        selected_color_id = color_options[selected_color_label]
        selected_color = next(color for color in colors if color.id == selected_color_id)

        with st.form(f"edit_color_form_{selected_color_id}"):
            col_name, col_hex, col_sort, col_active = st.columns([2, 1, 1, 1])
            edit_color_name = col_name.text_input(
                "Renk Adı",
                value=selected_color.name,
                key=f"color_{selected_color_id}_name",
            )
            edit_color_hex = col_hex.text_input(
                "Hex Kod",
                value=selected_color.hex_code or "",
                key=f"color_{selected_color_id}_hex",
            )
            edit_color_sort = col_sort.number_input(
                "Sıra",
                min_value=0,
                value=int(selected_color.sort_order or 0),
                step=1,
                key=f"color_{selected_color_id}_sort",
            )
            edit_color_active = col_active.checkbox(
                "Aktif",
                value=selected_color.is_active,
                key=f"color_{selected_color_id}_active",
            )
            update_color_clicked = st.form_submit_button("Rengi Güncelle", use_container_width=True)

        if update_color_clicked:
            clean_name = edit_color_name.strip()
            clean_hex = edit_color_hex.strip() or None
            if not clean_name:
                st.error("Renk adı zorunlu.")
            elif clean_hex and not _valid_hex_code(clean_hex):
                st.error("Hex kod #RRGGBB formatında olmalı.")
            else:
                try:
                    with get_session() as s:
                        duplicate = s.execute(
                            select(Color).where(
                                Color.name == clean_name,
                                Color.id != selected_color_id,
                            )
                        ).scalar_one_or_none()
                        if duplicate is not None:
                            st.error("Bu renk adı zaten var.")
                        else:
                            color = s.get(Color, selected_color_id)
                            old_value = {
                                "name": color.name,
                                "hex_code": color.hex_code,
                                "sort_order": color.sort_order,
                                "is_active": color.is_active,
                            }
                            color.name = clean_name
                            color.hex_code = clean_hex
                            color.sort_order = int(edit_color_sort)
                            color.is_active = edit_color_active
                            s.add(AuditLog(
                                user_id=admin_id,
                                action="color_update",
                                entity_type="color",
                                entity_id=color.id,
                                old_value=old_value,
                                new_value={
                                    "name": color.name,
                                    "hex_code": color.hex_code,
                                    "sort_order": color.sort_order,
                                    "is_active": color.is_active,
                                },
                            ))
                    clear_cached_queries()
                    queue_toast("Renk güncellendi.", icon="✅")
                    st.rerun()
                except Exception as exc:
                    st.error(f"Hata: {exc}")

        if selected_color.is_active:
            if st.button("Rengi Sil (Pasifleştir)", key=f"deactivate_color_{selected_color_id}", use_container_width=True):
                try:
                    with get_session() as s:
                        color = s.get(Color, selected_color_id)
                        old_state = color.is_active
                        color.is_active = False
                        s.add(AuditLog(
                            user_id=admin_id,
                            action="color_delete",
                            entity_type="color",
                            entity_id=color.id,
                            old_value={"is_active": old_state},
                            new_value={"is_active": False, "delete_mode": "soft"},
                        ))
                    clear_cached_queries()
                    queue_toast("Renk pasifleştirildi.", icon="✅")
                    st.rerun()
                except Exception as exc:
                    st.error(f"Hata: {exc}")

        rows = [
            {
                "Renk": color.name,
                "Hex": color.hex_code or "-",
                "Sıra": color.sort_order,
                "Durum": "Aktif" if color.is_active else "Pasif",
            }
            for color in colors
        ]
        st.dataframe(rows, use_container_width=True, hide_index=True)


# ---------------------------------------------------------------------------
# TAB 7 — AUDIT LOG
# ---------------------------------------------------------------------------
if _is_active("audit"):
    st.subheader("Audit Log")
    st.caption("Güvenlik ve operasyon açısından önemli işlemlerin kaydı.")

    with get_session() as s:
        action_options = list(s.execute(
            select(AuditLog.action).distinct().order_by(AuditLog.action)
        ).scalars())
        user_options = list(s.execute(
            select(User).order_by(User.full_name)
        ).scalars())

    col_action, col_user, col_limit = st.columns([2, 2, 1])
    selected_action = col_action.selectbox("İşlem", ["Tümü"] + action_options)
    selected_audit_user = col_user.selectbox(
        "Kullanıcı",
        [0] + [user.id for user in user_options],
        format_func=lambda user_id: (
            "Tümü" if user_id == 0 else _user_label(next(user for user in user_options if user.id == user_id))
        ),
    )
    audit_limit = col_limit.number_input("Kayıt", min_value=50, max_value=1000, value=200, step=50)

    with get_session() as s:
        query = select(AuditLog, User).outerjoin(User, User.id == AuditLog.user_id)
        if selected_action != "Tümü":
            query = query.where(AuditLog.action == selected_action)
        if selected_audit_user != 0:
            query = query.where(AuditLog.user_id == selected_audit_user)
        query = query.order_by(AuditLog.timestamp.desc()).limit(int(audit_limit))
        audit_rows = list(s.execute(query).all())

    if not audit_rows:
        st.info("Seçilen filtrelerde audit kaydı yok.")
    else:
        rows = []
        for log, user in audit_rows:
            rows.append({
                "Zaman": now_tr(log.timestamp).strftime("%Y-%m-%d %H:%M:%S") if log.timestamp else "-",
                "Kullanıcı": user.full_name if user else "-",
                "İşlem": log.action,
                "Varlık": log.entity_type or "-",
                "Varlık ID": log.entity_id or "-",
                "Eski Değer": log.old_value or "-",
                "Yeni Değer": log.new_value or "-",
            })
        st.dataframe(rows, use_container_width=True, hide_index=True)

if _is_active("users"):
    if editable_users and selected_user_id != admin_id:
            if st.button(
                "Kullanıcıyı Sil (Pasifleştir)",
                key=f"soft_delete_user_{selected_user_id}",
                use_container_width=True,
            ):
                try:
                    with get_session() as s:
                        target = s.get(User, selected_user_id)
                        old_state = target.is_active
                        target.is_active = False
                        s.add(AuditLog(
                            user_id=admin_id,
                            action="user_delete",
                            entity_type="user",
                            entity_id=target.id,
                            old_value={"is_active": old_state},
                            new_value={"is_active": False, "delete_mode": "soft"},
                        ))
                    clear_cached_queries()
                    queue_toast(f"'{selected_user.username}' pasifleştirildi.", icon="✅")
                    st.rerun()
                except Exception as exc:
                    st.error(f"Hata: {exc}")


# ---------------------------------------------------------------------------
# TAB 5 — BÖLÜMLER
# ---------------------------------------------------------------------------
if _is_active("departments"):
    st.subheader("Bölüm Yönetimi")
    st.caption("Üretim yerleri sabittir; buradan mevcut üretim yerlerinin altındaki bölümler eklenir, düzenlenir veya pasifleştirilir.")

    with get_session() as s:
        sites = list(s.execute(
            select(ProductionSite)
            .where(ProductionSite.is_active.is_(True))
            .order_by(ProductionSite.name)
        ).scalars())
        departments = list(s.execute(
            select(Department, ProductionSite)
            .join(ProductionSite, Department.production_site_id == ProductionSite.id)
            .order_by(ProductionSite.name, Department.name)
        ).all())

    if not sites:
        st.info("Aktif üretim yeri bulunamadı.")
    else:
        st.markdown("#### Yeni Bölüm Ekle")
        with st.form("create_department_form", clear_on_submit=True):
            site_options = {site.name: site.id for site in sites}
            create_site_name = st.selectbox("Üretim Yeri", list(site_options.keys()))
            create_department_name = st.text_input("Bölüm / Müşteri Adı")
            create_tonnage = st.number_input(
                "Haftalık Tonaj Hedefi",
                min_value=0.0,
                value=0.0,
                step=0.1,
                format="%.2f",
            )
            create_department_clicked = st.form_submit_button("Bölüm Ekle", use_container_width=True)

        if create_department_clicked:
            clean_name = create_department_name.strip()
            site_id = site_options[create_site_name]
            if not clean_name:
                st.error("Bölüm adı zorunlu.")
            else:
                try:
                    with get_session() as s:
                        existing = s.execute(
                            select(Department).where(
                                Department.production_site_id == site_id,
                                Department.name == clean_name,
                            )
                        ).scalar_one_or_none()
                        if existing is not None:
                            st.error("Bu üretim yeri altında aynı bölüm adı zaten var.")
                        else:
                            dept = Department(
                                production_site_id=site_id,
                                name=clean_name,
                                weekly_tonnage_target=Decimal(str(create_tonnage)),
                                is_active=True,
                            )
                            s.add(dept)
                            s.flush()
                            s.add(AuditLog(
                                user_id=admin_id,
                                action="department_create",
                                entity_type="department",
                                entity_id=dept.id,
                                new_value={
                                    "production_site_id": site_id,
                                    "name": dept.name,
                                    "weekly_tonnage_target": float(create_tonnage),
                                },
                            ))
                    clear_cached_queries()
                    queue_toast(f"'{clean_name}' bölümü eklendi.", icon="✅")
                    st.rerun()
                except Exception as exc:
                    st.error(f"Hata: {exc}")

        st.divider()
        st.markdown("#### Bölüm Düzenle / Sil")

        if not departments:
            st.info("Düzenlenecek bölüm yok.")
        else:
            dept_options = {
                f"{site.name} — {dept.name} ({'Aktif' if dept.is_active else 'Pasif'})": dept.id
                for dept, site in departments
            }
            selected_dept_label = st.selectbox("Düzenlenecek bölüm", list(dept_options.keys()))
            selected_dept_id = dept_options[selected_dept_label]
            selected_dept, selected_site = next(
                (dept, site) for dept, site in departments if dept.id == selected_dept_id
            )

            with st.form("edit_department_form"):
                edit_site_options = {site.name: site.id for site in sites}
                site_names = list(edit_site_options.keys())
                current_site_index = site_names.index(selected_site.name)
                edit_site_name = st.selectbox("Üretim Yeri", site_names, index=current_site_index)
                edit_department_name = st.text_input("Bölüm / Müşteri Adı", value=selected_dept.name)
                edit_tonnage = st.number_input(
                    "Haftalık Tonaj Hedefi",
                    min_value=0.0,
                    value=float(selected_dept.weekly_tonnage_target or 0),
                    step=0.1,
                    format="%.2f",
                )
                edit_department_active = st.checkbox("Aktif", value=selected_dept.is_active)
                edit_department_clicked = st.form_submit_button("Bölümü Güncelle", use_container_width=True)

            if edit_department_clicked:
                clean_name = edit_department_name.strip()
                new_site_id = edit_site_options[edit_site_name]
                if not clean_name:
                    st.error("Bölüm adı zorunlu.")
                else:
                    try:
                        with get_session() as s:
                            duplicate = s.execute(
                                select(Department).where(
                                    Department.production_site_id == new_site_id,
                                    Department.name == clean_name,
                                    Department.id != selected_dept_id,
                                )
                            ).scalar_one_or_none()
                            if duplicate is not None:
                                st.error("Bu üretim yeri altında aynı bölüm adı zaten var.")
                            else:
                                dept = s.get(Department, selected_dept_id)
                                old_value = {
                                    "production_site_id": dept.production_site_id,
                                    "name": dept.name,
                                    "weekly_tonnage_target": float(dept.weekly_tonnage_target or 0),
                                    "is_active": dept.is_active,
                                }
                                dept.production_site_id = new_site_id
                                dept.name = clean_name
                                dept.weekly_tonnage_target = Decimal(str(edit_tonnage))
                                dept.is_active = edit_department_active
                                s.add(AuditLog(
                                    user_id=admin_id,
                                    action="department_update",
                                    entity_type="department",
                                    entity_id=dept.id,
                                    old_value=old_value,
                                    new_value={
                                        "production_site_id": dept.production_site_id,
                                        "name": dept.name,
                                        "weekly_tonnage_target": float(edit_tonnage),
                                        "is_active": dept.is_active,
                                    },
                                ))
                        clear_cached_queries()
                        queue_toast("Bölüm güncellendi.", icon="✅")
                        st.rerun()
                    except Exception as exc:
                        st.error(f"Hata: {exc}")

            if st.button("Bölümü Sil (Pasifleştir)", key="soft_delete_department", use_container_width=True):
                try:
                    with get_session() as s:
                        dept = s.get(Department, selected_dept_id)
                        old_state = dept.is_active
                        dept.is_active = False
                        s.add(AuditLog(
                            user_id=admin_id,
                            action="department_delete",
                            entity_type="department",
                            entity_id=dept.id,
                            old_value={"is_active": old_state},
                            new_value={"is_active": False, "delete_mode": "soft"},
                        ))
                    clear_cached_queries()
                    queue_toast("Bölüm pasifleştirildi.", icon="✅")
                    st.rerun()
                except Exception as exc:
                    st.error(f"Hata: {exc}")

if _is_active("users"):
    st.divider()
    st.subheader("Mevcut Kullanıcılar")

    with get_session() as s:
        users = list(s.execute(
            select(User).order_by(User.username)
        ).scalars())

    if not users:
        st.info("Henüz kullanıcı yok.")
    else:
        for u in users:
            cols = st.columns([2, 3, 1, 1, 1])
            cols[0].write(f"**{u.username}**")
            cols[1].write(u.full_name)
            cols[2].write("Yönetici" if u.role == "admin" else "Kullanıcı")
            cols[3].write("Aktif" if u.is_active else "Pasif")

            # Kendini pasifleştirmesin
            if u.id == admin_id:
                cols[4].caption("(siz)")
            else:
                btn_label = "Pasifleştir" if u.is_active else "Aktif Et"
                if cols[4].button(btn_label, key=f"toggle_{u.id}"):
                    try:
                        with get_session() as s2:
                            target = s2.get(User, u.id)
                            old_state = target.is_active
                            target.is_active = not target.is_active
                            s2.add(AuditLog(
                                user_id=admin_id,
                                action="user_deactivate" if old_state else "user_activate",
                                entity_type="user",
                                entity_id=target.id,
                                old_value={"is_active": old_state},
                                new_value={"is_active": target.is_active},
                            ))
                        clear_cached_queries()
                        st.rerun()
                    except Exception as exc:
                        st.error(f"Hata: {exc}")


# ---------------------------------------------------------------------------
# TAB 2 — YETKİLENDİRME
# ---------------------------------------------------------------------------
if _is_active("perms"):
    st.subheader("Kullanıcı-Bölüm Yetkilendirme")
    st.caption("Bir kullanıcıyı seç, hangi bölümlerin sayımını girebileceğini belirle.")

    with get_session() as s:
        all_users = list(s.execute(
            select(User).where(User.is_active.is_(True)).order_by(User.username)
        ).scalars())
        all_depts = list(s.execute(
            select(Department, ProductionSite)
            .join(ProductionSite, Department.production_site_id == ProductionSite.id)
            .where(Department.is_active.is_(True))
            .order_by(ProductionSite.name, Department.name)
        ).all())

    if not all_users:
        st.info("Aktif kullanıcı yok.")
    elif not all_depts:
        st.info("Aktif bölüm yok.")
    else:
        selected_user_id = st.selectbox(
            "Kullanıcı seç",
            [u.id for u in all_users],
            format_func=lambda user_id: _user_label(next(u for u in all_users if u.id == user_id)),
            key="permission_user_select",
        )

        # Kullanıcının mevcut bölüm yetkilerini çek
        with get_session() as s:
            current_links = set(
                row[0] for row in s.execute(
                    select(UserDepartment.department_id)
                    .where(UserDepartment.user_id == selected_user_id)
                ).all()
            )

        st.write(f"**Mevcut yetkili olduğu bölüm sayısı:** {len(current_links)}")

        # Bölümleri üretim yerine göre grupla
        with st.form("perm_form"):
            st.write("Yetkili olduğu bölümleri işaretle:")
            new_selection: set[int] = set()

            grouped: dict[str, list[tuple[Department, ProductionSite]]] = {}
            for dept, site in all_depts:
                grouped.setdefault(site.name, []).append((dept, site))

            for site_name in sorted(grouped.keys()):
                with st.expander(site_name, expanded=False):
                    for dept, _site in grouped[site_name]:
                        checked = st.checkbox(
                            dept.name,
                            value=(dept.id in current_links),
                            key=f"perm_{selected_user_id}_{dept.id}",
                        )
                        if checked:
                            new_selection.add(dept.id)

            save_clicked = st.form_submit_button("Yetkileri Kaydet", use_container_width=True)

        if save_clicked:
            to_add = new_selection - current_links
            to_remove = current_links - new_selection

            if not to_add and not to_remove:
                st.info("Değişiklik yok.")
            else:
                try:
                    with get_session() as s:
                        for dept_id in to_add:
                            s.add(UserDepartment(
                                user_id=selected_user_id,
                                department_id=dept_id,
                            ))
                        for dept_id in to_remove:
                            link = s.execute(
                                select(UserDepartment).where(
                                    UserDepartment.user_id == selected_user_id,
                                    UserDepartment.department_id == dept_id,
                                )
                            ).scalar_one_or_none()
                            if link:
                                s.delete(link)
                        s.add(AuditLog(
                            user_id=admin_id,
                            action="user_departments_update",
                            entity_type="user",
                            entity_id=selected_user_id,
                            old_value={"department_ids": sorted(current_links)},
                            new_value={"department_ids": sorted(new_selection)},
                        ))
                    clear_cached_queries()
                    # Clear stale checkbox state so the next render reads
                    # fresh DB-derived values via `value=`.
                    for dept, _site in all_depts:
                        st.session_state.pop(f"perm_{selected_user_id}_{dept.id}", None)
                    queue_toast(
                        f"Güncellendi: +{len(to_add)} eklendi, -{len(to_remove)} kaldırıldı.",
                        icon="✅",
                    )
                    st.rerun()
                except Exception as exc:
                    st.error(f"Hata: {exc}")


# ---------------------------------------------------------------------------
# TAB — TONAJ HEDEFLERİ (üretim yeri × haftalık hedef, dönemsel)
# ---------------------------------------------------------------------------
if _is_active("targets"):
    st.subheader("Tonaj Hedefleri")
    st.caption(
        "Üretim yeri bazlı **haftalık** tonaj hedefleri. Girdiğiniz "
        "hedef, siz değiştirene kadar geçerlidir. Değiştirdiğinizde "
        "önceki hedef otomatik olarak yeni tarihin bir gün öncesine "
        "kapatılır ve geçmiş haftaların analizinde eski hedef kullanılır."
    )

    from datetime import date as _date, timedelta as _td

    def _next_monday(from_date: _date) -> _date:
        # 0=Mon..6=Sun → gelecek Pazartesi
        days_ahead = (7 - from_date.weekday()) % 7
        if days_ahead == 0:
            days_ahead = 7
        return from_date + _td(days=days_ahead)

    with get_session() as s:
        sites = list(s.execute(
            select(ProductionSite)
            .where(ProductionSite.is_active.is_(True))
            .order_by(ProductionSite.code)
        ).scalars())
        latest = latest_targets_by_site(s)
        # relationship'leri detach etmemek için isim + son hedef verisini
        # dict'e alıyoruz (session kapanınca ORM lazy-load patlıyor).
        latest_view = [
            {
                "site_id": site.id,
                "site_code": site.code,
                "site_name": site.name,
                "site_label": f"[{site.code}] {site.name}",
                "target": (
                    float(latest[site.id].weekly_target_ton)
                    if site.id in latest else None
                ),
                "effective_from": (
                    latest[site.id].effective_from
                    if site.id in latest else None
                ),
                "effective_to": (
                    latest[site.id].effective_to
                    if site.id in latest else None
                ),
            }
            for site in sites
        ]
        all_history = list_all_targets(s)
        history_view = [
            {
                "id": row.id,
                "site_id": row.production_site_id,
                "target": float(row.weekly_target_ton),
                "effective_from": row.effective_from,
                "effective_to": row.effective_to,
            }
            for row in all_history
        ]

    site_label_by_id = {v["site_id"]: v["site_label"] for v in latest_view}
    site_name_by_id = {v["site_id"]: v["site_name"] for v in latest_view}

    # ---- Aktif hedefler tablosu ----
    st.markdown("#### Şu An Geçerli Hedefler")
    if latest_view:
        df_active = pd.DataFrame([
            {
                "Kod": v["site_code"],
                "Üretim Yeri": v["site_name"],
                "Haftalık Hedef (t)": v["target"],
                "Geçerli Başlangıç": v["effective_from"],
                "Geçerli Bitiş": v["effective_to"] or "— (hâlâ geçerli)",
            }
            for v in latest_view
        ])
        st.dataframe(
            df_active,
            use_container_width=True,
            hide_index=True,
            column_config={
                "Haftalık Hedef (t)": st.column_config.NumberColumn(
                    format="%.2f",
                ),
            },
        )
    else:
        st.info("Henüz hedef tanımlı değil.")

    st.divider()

    # ---- Hedef gir / güncelle ----
    st.markdown("#### Hedef Gir / Güncelle")
    st.caption(
        "Geçerlilik tarihi bir Pazartesi olmalıdır (haftalık sayım "
        "Pazartesi'den itibaren geçerli). **Geçmişe dönük** giriş "
        "yapılabilir: eski bir tarih girildiğinde önceki/sonraki "
        "kayıtların geçerlilik aralıkları otomatik ayarlanır."
    )

    default_start = _next_monday(_date.today())
    with st.form("new_target_period_form", clear_on_submit=False):
        # key=... ekli -> Streamlit widget internal state'i tutarli;
        # rerun sonrasi UI ve submit'te giden deger ayni olur.
        start_date = st.date_input(
            "Geçerlilik Tarihi (Pazartesi)",
            value=default_start,
            min_value=_date(2020, 1, 6),
            key="new_target_start_date",
            help=(
                "Bu tarih dahil olmak üzere yeni hedefler geçerli — "
                "siz tekrar değiştirene kadar. Geçmiş tarih seçebilirsiniz. "
                "Aynı tarihe tekrar giriş yaparsanız mevcut hedef güncellenir."
            ),
        )
        st.markdown("**Üretim yeri hedefleri (ton):**")
        target_inputs: dict[int, float] = {}
        cols = st.columns(2)
        for i, v in enumerate(latest_view):
            col = cols[i % 2]
            with col:
                target_inputs[v["site_id"]] = st.number_input(
                    v["site_label"],
                    min_value=0.0,
                    value=float(v["target"] or 0.0),
                    step=1.0,
                    format="%.2f",
                    key=f"tgt_{v['site_id']}",
                )
        submitted = st.form_submit_button(
            "Hedefleri Kaydet", use_container_width=True, type="primary",
        )

    if submitted:
        if start_date.weekday() != 0:
            st.error(
                f"Başlangıç tarihi Pazartesi olmalı "
                f"(seçilen gün: {start_date.strftime('%A')})."
            )
        else:
            # 0 verilen siteler dahil edilmiyor (hedef girmediyseniz
            # kayıt oluşmasın; sıfır hedef mantıksız).
            payload = {
                sid: Decimal(str(val))
                for sid, val in target_inputs.items()
                if val > 0
            }
            if not payload:
                st.error("En az bir üretim yeri için pozitif hedef girin.")
            else:
                try:
                    with get_session() as s:
                        created = create_target_period(
                            s, start_date, payload, created_by=admin_id,
                        )
                        s.add(AuditLog(
                            user_id=admin_id,
                            action="site_target_period_create",
                            entity_type="site_tonnage_targets",
                            new_value={
                                "effective_from": start_date.isoformat(),
                                "count": len(created),
                                "targets": {
                                    site_label_by_id.get(sid, str(sid)): float(v)
                                    for sid, v in payload.items()
                                },
                            },
                        ))
                    clear_cached_queries()
                    queue_toast(
                        f"{len(created)} üretim yeri için hedef kaydedildi.",
                        icon="✅",
                    )
                    st.rerun()
                except Exception as exc:
                    st.error(f"Hata: {exc}")

    st.divider()

    # ---- Geçmiş kayıtlar / silme ----
    with st.expander(f"📚 Tüm Hedef Geçmişi ({len(history_view)})", expanded=False):
        if not history_view:
            st.info("Kayıt yok.")
        else:
            df_hist = pd.DataFrame([
                {
                    "ID": h["id"],
                    "Üretim Yeri": site_label_by_id.get(h["site_id"], "?"),
                    "Hedef (t/hafta)": h["target"],
                    "Geçerli Başlangıç": h["effective_from"],
                    "Geçerli Bitiş": h["effective_to"] or "— (hâlâ geçerli)",
                }
                for h in history_view
            ])
            st.dataframe(df_hist, use_container_width=True, hide_index=True)

            st.markdown("**Kayıt Sil** (yanlış girilen hedef için)")
            delete_id = st.number_input(
                "Silinecek Kayıt ID",
                min_value=0, step=1, value=0,
                key="delete_target_id",
            )
            if st.button("Sil", type="secondary"):
                if delete_id <= 0:
                    st.error("Geçerli bir ID girin.")
                else:
                    try:
                        with get_session() as s:
                            row = s.get(SiteTonnageTarget, int(delete_id))
                            if row is None:
                                st.error(f"ID {delete_id} bulunamadı.")
                            else:
                                snapshot = {
                                    "site_id": row.production_site_id,
                                    "target": float(row.weekly_target_ton),
                                    "effective_from": row.effective_from.isoformat(),
                                    "effective_to": (
                                        row.effective_to.isoformat()
                                        if row.effective_to else None
                                    ),
                                }
                                delete_site_target(s, int(delete_id))
                                s.add(AuditLog(
                                    user_id=admin_id,
                                    action="site_target_delete",
                                    entity_type="site_tonnage_targets",
                                    entity_id=int(delete_id),
                                    old_value=snapshot,
                                ))
                        clear_cached_queries()
                        queue_toast(
                            f"ID {delete_id} silindi.", icon="🗑",
                        )
                        st.rerun()
                    except Exception as exc:
                        st.error(f"Hata: {exc}")


# ---------------------------------------------------------------------------
# TAB — SAYIM ALANLARI (üretim yerine göre form alan yapılandırması)
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# TAB — TONAJ YÜKLE (haftalık yarı mamul stok Excel'i)
# ---------------------------------------------------------------------------
if _is_active("tonaj_upload"):
    st.subheader("Tonaj Yükle")
    st.caption(
        "Haftalık yarı mamul stok tonajını Excel'den yükle. Excel "
        "**2 sütunlu** olmalı: **Üretim yeri** (kod), **Stok Miktarı "
        "(kg)**. Aynı üretim yerinin tüm depolarının stokları "
        "toplanır, kg → ton çevrilir, seçili haftaya kaydedilir. "
        "Aynı haftaya tekrar yükleme yapılırsa önceki veriler "
        "silinip yenisi yazılır."
    )

    # ---- Kod duzenleme expander'i ----
    with st.expander(
        "🔧 Üretim Yeri Kodlarını Düzenle (Excel'deki kodlarla eşleşmiyorsa)",
        expanded=False,
    ):
        st.caption(
            "Excel'den gelen 'Üretim yeri' sütununun buradaki kod ile "
            "birebir eşleşmesi gerekir. Yanlışsa aşağıdan düzelt, "
            "kaydet, sonra Excel'i tekrar yükle."
        )
        with get_session() as _s_code:
            _sites_edit = list(_s_code.execute(
                select(ProductionSite)
                .order_by(ProductionSite.name)
            ).scalars())
            _sites_view = [
                {"id": s.id, "code": s.code, "name": s.name}
                for s in _sites_edit
            ]

        with st.form("edit_site_codes_form", clear_on_submit=False):
            _new_codes: dict[int, str] = {}
            for sv in _sites_view:
                c1_e, c2_e = st.columns([2, 1])
                c1_e.markdown(
                    f"<div style='padding-top:0.6rem'>{sv['name']}</div>",
                    unsafe_allow_html=True,
                )
                _new_codes[sv["id"]] = c2_e.text_input(
                    "Kod",
                    value=sv["code"],
                    key=f"site_code_edit_{sv['id']}",
                    label_visibility="collapsed",
                )
            _save_codes = st.form_submit_button(
                "Kodları Kaydet", type="secondary",
                use_container_width=True,
            )
        if _save_codes:
            try:
                _changes = []
                with get_session() as _s_code:
                    for sv in _sites_view:
                        _entered = (_new_codes[sv["id"]] or "").strip()
                        if not _entered:
                            continue
                        if _entered != sv["code"]:
                            _row = _s_code.get(ProductionSite, sv["id"])
                            _old = _row.code
                            _row.code = _entered
                            _changes.append((sv["name"], _old, _entered))
                    if _changes:
                        _s_code.add(AuditLog(
                            user_id=admin_id,
                            action="site_code_update",
                            entity_type="production_sites",
                            new_value={
                                "changes": [
                                    {"site": n, "old": o, "new": n2}
                                    for n, o, n2 in _changes
                                ],
                            },
                        ))
                clear_cached_queries()
                if _changes:
                    queue_toast(
                        f"{len(_changes)} kod güncellendi.", icon="✅",
                    )
                else:
                    queue_toast("Değişiklik yok.", icon="ℹ")
                st.rerun()
            except Exception as _exc:
                st.error(f"Hata: {_exc}")

    # ---- Dolu Konteyner Basina Tonaj Oranlari expander ----
    with st.expander(
        "📐 Dolu Konteyner Başına Tonaj Oranları (t/konteyner)",
        expanded=False,
    ):
        st.caption(
            "**Bu oran nedir?** Sayım formunda 'Dolu' alanı kapalı "
            "olan siteler için dolu konteyner adedi hesaplanır: "
            "`ceil(tonaj / oran)`. Örnek: oran 0,48 t/konteyner, "
            "haftalık tonaj 24 t → 24/0,48 = 50 konteyner."
            "\n\n**Boş bıraktığın site** (0,00) → hesap yapılmaz, "
            "Excel'den yüklediğinde dolu adet 0 yazılır."
            "\n\n**Oranı değiştirdiğinde** sadece BUNDAN SONRA "
            "yükleyeceğin haftalar yeni orana göre hesaplanır — "
            "geçmiş haftalara dokunulmaz. Bir haftayı yeniden "
            "hesaplatmak istersen o haftayı Excel'den tekrar yükle."
            "\n\n**Etkilenen alanlar:** Dolu Konteyner Sayısı Özeti "
            "sheet + Grafikler'deki dolu chart'ları + Üretim Yeri "
            "Karşılaştırma + Üretim Yeri Özeti."
        )

        # TR ondaliki parse (0,48 veya 0.48 kabul)
        def _parse_tr_number(text: str) -> float | None:
            if text is None: return None
            t = text.strip().replace(" ", "")
            if not t: return None
            # Son , veya . ondalik ayraci say
            last_c = t.rfind(",")
            last_d = t.rfind(".")
            dpos = max(last_c, last_d)
            if dpos == -1:
                norm = t
            else:
                int_p = t[:dpos].replace(".", "").replace(",", "")
                dec_p = t[dpos + 1:]
                norm = f"{int_p}.{dec_p}" if dec_p else int_p
            try:
                v = float(norm)
                return v if v >= 0 else None
            except ValueError:
                return None

        def _fmt_tr(v: float) -> str:
            if not v or v == 0:
                return "0,00"
            return f"{v:.2f}".replace(".", ",")

        with get_session() as _s_ratio:
            _sites_ratio = list(_s_ratio.execute(
                select(ProductionSite)
                .where(ProductionSite.is_active.is_(True))
                .order_by(ProductionSite.code)
            ).scalars())
            _current_ratios = get_ratios_all(_s_ratio)
            _sites_ratio_view = [
                {
                    "id": s.id, "code": s.code, "name": s.name,
                    "ratio": (
                        float(_current_ratios[s.id])
                        if s.id in _current_ratios else 0.0
                    ),
                }
                for s in _sites_ratio
            ]

        with st.form("edit_ratio_form", clear_on_submit=False):
            _new_ratios_raw: dict[int, str] = {}
            for sv in _sites_ratio_view:
                c1_r, c2_r = st.columns([2, 1])
                c1_r.markdown(
                    f"<div style='padding-top:0.6rem'>"
                    f"[{sv['code']}] {sv['name']}</div>",
                    unsafe_allow_html=True,
                )
                _new_ratios_raw[sv["id"]] = c2_r.text_input(
                    "Oran (t/konteyner)",
                    value=_fmt_tr(sv["ratio"]),
                    key=f"ratio_edit_{sv['id']}",
                    label_visibility="collapsed",
                    placeholder="örn. 0,48",
                    help="Virgül veya nokta ondalık ayracı kabul edilir.",
                )
            _save_ratios = st.form_submit_button(
                "Oranları Kaydet", type="secondary",
                use_container_width=True,
            )
        if _save_ratios:
            try:
                _ratio_changes = []
                _parse_errors: list[str] = []
                with get_session() as _s_ratio:
                    for sv in _sites_ratio_view:
                        _txt = _new_ratios_raw[sv["id"]]
                        _new_v = _parse_tr_number(_txt)
                        if _txt.strip() and _new_v is None:
                            _parse_errors.append(
                                f"{sv['name']}: '{_txt}' geçerli sayı değil"
                            )
                            continue
                        _cur_v = sv["ratio"]
                        if _new_v and _new_v > 0 and abs(_new_v - _cur_v) > 1e-6:
                            # recompute_existing=False -> gecmis
                            # haftalari dokunma (kullanici istegi)
                            upsert_ratio(
                                _s_ratio, sv["id"],
                                Decimal(str(_new_v)),
                                updated_by=admin_id,
                                recompute_existing=False,
                            )
                            _ratio_changes.append(
                                (sv["name"], _cur_v, _new_v)
                            )
                    if _ratio_changes:
                        _s_ratio.add(AuditLog(
                            user_id=admin_id,
                            action="site_container_ratio_update",
                            entity_type="site_container_ratio",
                            new_value={
                                "changes": [
                                    {"site": n, "old": o, "new": nv}
                                    for n, o, nv in _ratio_changes
                                ],
                            },
                        ))
                clear_cached_queries()
                if _parse_errors:
                    for e in _parse_errors:
                        st.error(e)
                if _ratio_changes:
                    queue_toast(
                        f"{len(_ratio_changes)} oran güncellendi. "
                        f"Bundan sonraki Excel yüklemelerinde geçerli.",
                        icon="✅",
                    )
                elif not _parse_errors:
                    queue_toast("Değişiklik yok.", icon="ℹ")
                st.rerun()
            except Exception as _exc:
                st.error(f"Hata: {_exc}")

    st.divider()

    from datetime import date as _date_up, timedelta as _td_up
    import io as _io_up

    def _upload_next_monday(d: _date_up) -> _date_up:
        days = (7 - d.weekday()) % 7 or 7
        return d + _td_up(days=days)

    def _upload_date_to_week_iso(d: _date_up) -> str:
        y, w, _ = d.isocalendar()
        return f"{y}-W{w:02d}"

    col_a, col_b = st.columns([1, 2])
    with col_a:
        _upload_week_date = st.date_input(
            "Hafta (o haftanın Pazartesi'sini seç)",
            value=_upload_next_monday(_date_up.today()) - _td_up(days=7),
            key="tonaj_upload_week_pick",
        )
        if _upload_week_date.weekday() != 0:
            st.warning(
                f"Pazartesi seç lütfen — bugün "
                f"{_upload_week_date.strftime('%A')}."
            )
        upload_week_iso = _upload_date_to_week_iso(_upload_week_date)
        st.caption(f"ISO hafta: **{upload_week_iso}**")

    with col_b:
        uploaded_file = st.file_uploader(
            "Excel dosyası (.xlsx)",
            type=["xlsx"],
            key="tonaj_upload_file",
        )

    if uploaded_file is not None:
        try:
            from openpyxl import load_workbook as _lw_up
            _wb_up = _lw_up(_io_up.BytesIO(uploaded_file.read()), data_only=True)
            _ws_up = _wb_up.active

            # Basliktan sonraki satirlari oku
            _totals_kg: dict[str, float] = {}
            _row_count = 0
            _bad_rows: list[tuple[int, str]] = []
            for _r_idx, _row in enumerate(
                _ws_up.iter_rows(min_row=2, values_only=True),
                start=2,
            ):
                if _row is None or len(_row) < 2:
                    continue
                _code_raw = _row[0]
                _stok_raw = _row[1]
                if _code_raw is None and _stok_raw is None:
                    continue
                # Kod string'e cevir (2401 int gelirse '2401' str)
                _code_str = str(_code_raw).strip() if _code_raw is not None else ""
                if not _code_str:
                    _bad_rows.append((_r_idx, "Üretim yeri kodu boş"))
                    continue
                # Stok: float
                try:
                    _stok_kg = float(_stok_raw) if _stok_raw is not None else 0.0
                except (TypeError, ValueError):
                    _bad_rows.append((_r_idx, f"Stok sayı değil: {_stok_raw!r}"))
                    continue
                _totals_kg[_code_str] = _totals_kg.get(_code_str, 0.0) + _stok_kg
                _row_count += 1

            # Kod -> site eslesmesi + tonaj-portal-girisi kontrolu
            with get_session() as _s_up:
                _sites_up = list(_s_up.execute(
                    select(ProductionSite).where(
                        ProductionSite.is_active.is_(True)
                    )
                ).scalars())
                # Hangi siteler tonaji portal formundan giriyor?
                # (show_tonnage=True). Onlari upload'dan cikartip
                # cift sayimi engelleyecegiz.
                _portal_tonaj_site_ids: set[int] = set()
                for _s_it in _sites_up:
                    _cfg_it = get_count_fields_config(_s_up, _s_it.id)
                    if _cfg_it.show_tonnage:
                        _portal_tonaj_site_ids.add(_s_it.id)
            _code_to_site = {s.code: (s.id, s.name) for s in _sites_up}

            # Preview satirlari
            _preview = []
            _matched_count = 0
            _unmatched_codes = []
            _portal_conflict = []  # portalden tonaj giren siteler
            for _code, _kg_sum in sorted(_totals_kg.items()):
                _ton = _kg_sum / 1000.0
                if _code in _code_to_site:
                    _sid, _sname = _code_to_site[_code]
                    if _sid in _portal_tonaj_site_ids:
                        _preview.append({
                            "Kod": _code,
                            "Üretim Yeri": _sname,
                            "Toplam (kg)": round(_kg_sum, 3),
                            "Ton": round(_ton, 3),
                            "Durum": "⛔ Atlandı (portal girişi)",
                        })
                        _portal_conflict.append(_sname)
                    else:
                        _preview.append({
                            "Kod": _code,
                            "Üretim Yeri": _sname,
                            "Toplam (kg)": round(_kg_sum, 3),
                            "Ton": round(_ton, 3),
                            "Durum": "✓ Eşleşti",
                        })
                        _matched_count += 1
                else:
                    _preview.append({
                        "Kod": _code,
                        "Üretim Yeri": "—",
                        "Toplam (kg)": round(_kg_sum, 3),
                        "Ton": round(_ton, 3),
                        "Durum": "⚠ Eşleşmedi",
                    })
                    _unmatched_codes.append(_code)

            m1, m2, m3, m4 = st.columns(4)
            m1.metric("Satır Okundu", _row_count)
            m2.metric("Farklı Kod", len(_totals_kg))
            m3.metric("Yazılacak Site", _matched_count)
            m4.metric("Eşleşmeyen Kod", len(_unmatched_codes))

            if _portal_conflict:
                st.warning(
                    f"⛔ {len(_portal_conflict)} site portal üzerinden "
                    f"tonaj giriyor, Excel'den yazılmayacak (çift "
                    f"sayımı engellemek için): "
                    f"**{', '.join(_portal_conflict)}**"
                )

            if _bad_rows:
                with st.expander(
                    f"⚠ {len(_bad_rows)} satır atlandı (format hatası)",
                    expanded=False,
                ):
                    for _rn, _msg in _bad_rows[:50]:
                        st.text(f"Satır {_rn}: {_msg}")

            st.markdown("#### Önizleme")
            # Streamlit NumberColumn locale-agnostic nokta kullanıyor.
            # Virgül için Toplam(kg) ve Ton'u TR-format string'e
            # çevirip TextColumn ile göster; internal _preview
            # listesinde float değerler save akışında kullanılır.
            def _fmt_tr_num(v: float, dec: int) -> str:
                s = f"{v:,.{dec}f}"
                # 1,234.567 -> 1.234,567
                return s.replace(",", "X").replace(".", ",").replace("X", ".")
            _df_preview = pd.DataFrame(_preview).copy()
            if "Toplam (kg)" in _df_preview.columns:
                _df_preview["Toplam (kg)"] = _df_preview["Toplam (kg)"].apply(
                    lambda v: _fmt_tr_num(float(v), 2)
                )
            if "Ton" in _df_preview.columns:
                _df_preview["Ton"] = _df_preview["Ton"].apply(
                    lambda v: _fmt_tr_num(float(v), 3)
                )
            st.dataframe(
                _df_preview,
                use_container_width=True,
                hide_index=True,
                column_config={
                    "Toplam (kg)": st.column_config.TextColumn(),
                    "Ton": st.column_config.TextColumn(),
                },
            )

            _valid_writes = [p for p in _preview if p["Durum"].startswith("✓")]
            if not _valid_writes:
                st.error("Kaydedilecek eşleşen satır yok.")
            else:
                st.info(
                    f"**{upload_week_iso}** haftasına **{len(_valid_writes)} "
                    f"üretim yeri** için tonaj yazılacak. "
                    f"Aynı haftada mevcut kayıtlar **silinip yenisi yazılır**."
                )
                if st.button(
                    "Kaydet", type="primary", use_container_width=True,
                    key="tonaj_upload_save",
                ):
                    try:
                        with get_session() as _s_up:
                            # Onceki uploadi bu hafta icin sil (upsert
                            # semantik icin)
                            _s_up.execute(
                                delete(ManualSiteAggregate)
                                .where(
                                    ManualSiteAggregate.week_iso == upload_week_iso,
                                    ManualSiteAggregate.site_id.in_(
                                        [
                                            _code_to_site[p["Kod"]][0]
                                            for p in _valid_writes
                                        ]
                                    ),
                                )
                            )
                            _s_up.flush()
                            # Yeni tonajlari yaz + dolu adedini oran
                            # varsa hesapla (ceil(ton/ratio))
                            _ratios_now = get_ratios_all(_s_up)
                            for p in _valid_writes:
                                _sid, _ = _code_to_site[p["Kod"]]
                                _r = _ratios_now.get(_sid)
                                _full_calc = compute_full_from_tonnage(
                                    p["Ton"], _r,
                                )
                                _row_up = ManualSiteAggregate(
                                    week_iso=upload_week_iso,
                                    site_id=_sid,
                                    empty_total=0,
                                    full_total=(
                                        _full_calc if _full_calc is not None else 0
                                    ),
                                    tonnage_total=Decimal(str(p["Ton"])),
                                    created_by=admin_id,
                                )
                                _s_up.add(_row_up)
                            _s_up.add(AuditLog(
                                user_id=admin_id,
                                action="tonaj_upload",
                                entity_type="manual_site_aggregates",
                                new_value={
                                    "week_iso": upload_week_iso,
                                    "site_count": len(_valid_writes),
                                    "total_ton": round(sum(
                                        p["Ton"] for p in _valid_writes
                                    ), 3),
                                    "sites": {
                                        p["Kod"]: p["Ton"]
                                        for p in _valid_writes
                                    },
                                },
                            ))
                        clear_cached_queries()
                        queue_toast(
                            f"{upload_week_iso}: {len(_valid_writes)} site "
                            f"tonajı kaydedildi.",
                            icon="✅",
                        )
                        st.rerun()
                    except Exception as exc:
                        st.error(f"Kaydetme hatası: {exc}")

        except Exception as exc:
            st.error(f"Excel okunamadı: {exc}")


if _is_active("count_fields"):
    st.subheader("Sayım Alanları")
    st.caption(
        "Üretim yerine göre sayım giriş formunda hangi alanların "
        "gösterileceği. Kapatılan alan formda gözükmez ve sayım "
        "0 olarak kaydedilir. Tonaj kapatılırsa o site tonaj girmez."
    )

    _FIELD_KEYS = [
        ("show_empty",   "Boş"),
        ("show_wip",     "Proseste"),
        ("show_full",    "Dolu"),
        ("show_kanban",  "Kanban"),
        ("show_scrap",   "Hurda"),
        ("show_rondela", "Rondela"),
        ("show_tonnage", "Tonaj"),
    ]

    with get_session() as _s:
        _sites = list(_s.execute(
            select(ProductionSite)
            .where(ProductionSite.is_active.is_(True))
            .order_by(ProductionSite.code)
        ).scalars())
        _rows_view = []
        for site in _sites:
            cfg = get_count_fields_config(_s, site.id)
            _rows_view.append({
                "site_id": site.id,
                "code": site.code,
                "name": site.name,
                "show_empty":   cfg.show_empty,
                "show_wip":     cfg.show_wip,
                "show_full":    cfg.show_full,
                "show_kanban":  cfg.show_kanban,
                "show_scrap":   cfg.show_scrap,
                "show_rondela": cfg.show_rondela,
                "show_tonnage": cfg.show_tonnage,
            })

    st.markdown("#### Şu Anki Ayarlar")
    st.dataframe(
        pd.DataFrame([
            {
                "Kod": r["code"],
                "Üretim Yeri": r["name"],
                **{
                    lbl: ("✓" if r[key] else "—")
                    for key, lbl in _FIELD_KEYS
                },
            }
            for r in _rows_view
        ]),
        use_container_width=True,
        hide_index=True,
    )

    st.divider()
    st.markdown("#### Ayarı Değiştir")

    # KRITIK: selectbox form DISINDA — form icindeki widget'lar Submit'e
    # kadar Python degiskenini guncellemez, boylece site degisince
    # checkboxlar eski site'nin config'iyle kalirdi. Disarida
    # selectbox degisimi rerun tetikler, formu yeni site'yle yeniden
    # cizeriz.
    site_options = {
        f"[{r['code']}] {r['name']}": r["site_id"]
        for r in _rows_view
    }
    selected_site_label = st.selectbox(
        "Üretim Yeri", list(site_options.keys()),
        key="cfg_site_pick",
    )
    selected_site_id = site_options[selected_site_label]
    current = next(
        r for r in _rows_view if r["site_id"] == selected_site_id
    )

    with st.form(
        f"count_fields_form_{selected_site_id}",
        clear_on_submit=False,
    ):
        cols = st.columns(3)
        _picks: dict[str, bool] = {}
        for i, (key, lbl) in enumerate(_FIELD_KEYS):
            col = cols[i % 3]
            with col:
                # Key'e site_id ekli — her site icin ayri widget
                # instance; DB'den gelen value dogru yansir.
                _picks[key] = st.checkbox(
                    lbl, value=current[key],
                    key=f"cfg_{key}_{selected_site_id}",
                )
        submitted = st.form_submit_button(
            "Kaydet", use_container_width=True, type="primary",
        )

    if submitted:
        try:
            with get_session() as _s:
                row = upsert_count_fields_config(
                    _s, selected_site_id,
                    show_empty=_picks["show_empty"],
                    show_wip=_picks["show_wip"],
                    show_full=_picks["show_full"],
                    show_kanban=_picks["show_kanban"],
                    show_scrap=_picks["show_scrap"],
                    show_rondela=_picks["show_rondela"],
                    show_tonnage=_picks["show_tonnage"],
                    updated_by=admin_id,
                )
                _s.add(AuditLog(
                    user_id=admin_id,
                    action="site_count_config_update",
                    entity_type="site_count_config",
                    entity_id=selected_site_id,
                    old_value={
                        k: current[k] for k, _ in _FIELD_KEYS
                    },
                    new_value={
                        "site_label": selected_site_label,
                        **{k: _picks[k] for k, _ in _FIELD_KEYS},
                    },
                ))
            clear_cached_queries()
            queue_toast(
                f"{selected_site_label} sayım alanları güncellendi.",
                icon="✅",
            )
            st.rerun()
        except Exception as exc:
            st.error(f"Hata: {exc}")


# ---------------------------------------------------------------------------
# TAB — SAYIM TAKVİMİ (admin-konfigüre edilebilir pencere)
# ---------------------------------------------------------------------------
if _is_active("schedule"):
    st.subheader("Sayım Takvimi")
    st.caption(
        "Haftanın hangi günü ve saat aralığında sayım girişinin açık "
        "olacağını buradan yönetin. Değişiklik anında geçerli olur — "
        "tüm kullanıcılar yeni günde/saatte veri girebilir."
    )

    with get_session() as _s:
        current_schedule = load_schedule(_s)
    cur_day, cur_open, cur_close = current_schedule

    st.info(f"**Aktif takvim:** {format_schedule_human(current_schedule)}")

    weekday_options = list(range(1, 8))  # 1=Mon..7=Sun
    hour_options = list(range(24))

    with st.form("schedule_form"):
        sc_day = st.selectbox(
            "Gün",
            weekday_options,
            index=weekday_options.index(cur_day),
            format_func=weekday_name_tr,
            key="schedule_day",
        )
        col_open, col_close = st.columns(2)
        sc_open = col_open.selectbox(
            "Açılış saati",
            hour_options,
            index=cur_open,
            format_func=lambda h: f"{h:02d}:00",
            key="schedule_open",
        )
        sc_close = col_close.selectbox(
            "Kapanış saati",
            list(range(1, 25)),
            index=max(cur_close - 1, 0),
            format_func=lambda h: f"{h:02d}:00",
            key="schedule_close",
        )
        save_schedule_clicked = st.form_submit_button(
            "Takvimi Güncelle", use_container_width=True, type="primary",
        )

    if save_schedule_clicked:
        if sc_close <= sc_open:
            st.error("Kapanış saati açılış saatinden büyük olmalı.")
        elif (sc_day, sc_open, sc_close) == (cur_day, cur_open, cur_close):
            queue_toast("Değişiklik yapılmadı — değerler zaten kayıtlı.", icon="ℹ️")
            st.rerun()
        else:
            try:
                with get_session() as s:
                    row = s.execute(
                        select(SubmissionSchedule).where(SubmissionSchedule.id == 1)
                    ).scalar_one_or_none()
                    old_value = (
                        {
                            "day_of_week": row.day_of_week,
                            "open_hour": row.open_hour,
                            "close_hour": row.close_hour,
                        }
                        if row is not None
                        else {
                            "day_of_week": DEFAULT_SCHEDULE[0],
                            "open_hour": DEFAULT_SCHEDULE[1],
                            "close_hour": DEFAULT_SCHEDULE[2],
                        }
                    )
                    if row is None:
                        row = SubmissionSchedule(
                            id=1,
                            day_of_week=int(sc_day),
                            open_hour=int(sc_open),
                            close_hour=int(sc_close),
                            updated_by=admin_id,
                        )
                        s.add(row)
                    else:
                        row.day_of_week = int(sc_day)
                        row.open_hour = int(sc_open)
                        row.close_hour = int(sc_close)
                        row.updated_by = admin_id
                    s.add(AuditLog(
                        user_id=admin_id,
                        action="schedule_update",
                        entity_type="submission_schedule",
                        entity_id=1,
                        old_value=old_value,
                        new_value={
                            "day_of_week": int(sc_day),
                            "open_hour": int(sc_open),
                            "close_hour": int(sc_close),
                        },
                    ))
                clear_cached_queries()
                queue_toast(
                    f"Takvim güncellendi: {format_schedule_human((int(sc_day), int(sc_open), int(sc_close)))}",
                    icon="✅",
                )
                st.rerun()
            except Exception as exc:
                st.error(f"Hata: {exc}")


# ---------------------------------------------------------------------------
# TAB 3 — GEÇ GİRİŞ PENCERESİ
# ---------------------------------------------------------------------------
if _is_active("late"):
    st.subheader("Geç Giriş Penceresi")
    st.caption("Kapanmış bir hafta için hafta geneli veya kullanıcı özelinde sayım girişi açar.")

    with get_session() as s:
        known_weeks = list(s.execute(
            select(CountSubmission.week_iso)
            .distinct()
            .order_by(CountSubmission.week_iso.desc())
        ).scalars())
        late_users = list(s.execute(
            select(User)
            .where(User.is_active.is_(True))
            .order_by(User.full_name)
        ).scalars())
        user_departments_for_late = list(s.execute(
            select(UserDepartment.user_id, Department, ProductionSite)
            .join(Department, Department.id == UserDepartment.department_id)
            .join(ProductionSite, ProductionSite.id == Department.production_site_id)
            .where(Department.is_active.is_(True))
            .order_by(ProductionSite.name, Department.name)
        ).all())

    current_week = current_week_iso()
    known_weeks = _merge_week_options(_recent_week_options(12), known_weeks)

    # Default kapanış zamanı: bu haftanın sonu (Pazar 23:59).
    # Admin istediği gibi tarih + saat seçebilir, herhangi bir üst sınır yok.
    _now = now_tr()
    _days_until_sunday = (6 - _now.weekday()) % 7  # Pzt=0, Pzr=6
    default_closes_at = (_now + timedelta(days=_days_until_sunday)).replace(
        hour=23, minute=59, second=0, microsecond=0
    )
    if default_closes_at <= _now:
        default_closes_at = _now + timedelta(hours=2)
    st.caption(
        "Pencere kapanış zamanını dilediğin gibi seç — tarih ve saatte "
        "bir üst sınır yok. Default 'bu haftanın sonu' (Pazar 23:59)."
    )
    late_scope = st.radio(
        "İzin kapsamı",
        ["Kullanıcı özel", "Hafta geneli"],
        horizontal=True,
        help="Kullanıcı özel izin yalnızca seçilen kullanıcıya açılır. Hafta geneli izin o haftadaki yetkili tüm kullanıcıları kapsar.",
    )

    selected_late_user_id = None
    selected_late_department_id = None
    if late_scope == "Kullanıcı özel":
        if not late_users:
            st.info("Aktif kullanıcı bulunamadı.")
            st.stop()
        selected_late_user_id = st.selectbox(
            "Kullanıcı",
            [user.id for user in late_users],
            format_func=lambda user_id: _user_label(next(user for user in late_users if user.id == user_id)),
            key="late_user_select",
        )
        dept_options_for_user = [
            (dept, site)
            for user_id, dept, site in user_departments_for_late
            if user_id == selected_late_user_id
        ]
        dept_scope_options = [0] + [dept.id for dept, _site in dept_options_for_user]
        selected_late_department_id = st.selectbox(
            "Bölüm kapsamı",
            dept_scope_options,
            format_func=lambda dept_id: (
                "Yetkili olduğu tüm bölümler"
                if dept_id == 0 else
                next(
                    f"{site.name} — {dept.name}"
                    for dept, site in dept_options_for_user
                    if dept.id == dept_id
                )
            ),
            key="late_department_scope",
        )
        if selected_late_department_id == 0:
            selected_late_department_id = None

    # Süre presetleri — tek tık seçim. "Özel"i seçince date+time inputu
    # aktif olur, kalanlarda otomatik hesaplanır.
    duration_choice = st.radio(
        "Pencere ne kadar açık kalsın?",
        ["1 saat", "4 saat", "Bugün sonu", "Yarın aynı saat", "Hafta sonu", "1 hafta", "Özel"],
        horizontal=True,
        index=4,  # default: hafta sonu
    )

    def _compute_closes_at(choice: str) -> "datetime":
        n = now_tr()
        if choice == "1 saat":
            return n + timedelta(hours=1)
        if choice == "4 saat":
            return n + timedelta(hours=4)
        if choice == "Bugün sonu":
            return n.replace(hour=23, minute=59, second=0, microsecond=0)
        if choice == "Yarın aynı saat":
            return n + timedelta(days=1)
        if choice == "Hafta sonu":
            days = (6 - n.weekday()) % 7
            target = (n + timedelta(days=days)).replace(
                hour=23, minute=59, second=0, microsecond=0
            )
            return target if target > n else (n + timedelta(hours=2))
        if choice == "1 hafta":
            return n + timedelta(days=7)
        return default_closes_at  # "Özel" → date+time inputlarını kullan

    with st.form("late_window_form"):
        selected_week = st.selectbox(
            "Hafta",
            known_weeks,
            index=0,
            format_func=lambda w: f"{w} — {format_week_human(w)}",
        )
        if duration_choice == "Özel":
            col_date, col_time = st.columns(2)
            closes_date = col_date.date_input("Kapanış tarihi", value=default_closes_at.date())
            closes_time = col_time.time_input("Kapanış saati", value=default_closes_at.time().replace(microsecond=0))
        else:
            closes_date = None
            closes_time = None
            preview = _compute_closes_at(duration_choice)
            st.caption(f"Pencere şu zamana kadar açık kalacak: **{preview:%d %B %Y, %H:%M}**")
        reason = st.text_area("Açıklama", placeholder="Örn. bölüm sayımı zamanında tamamlanamadı")
        open_clicked = st.form_submit_button("Pencereyi Aç / Güncelle", use_container_width=True)

    if open_clicked:
        if duration_choice == "Özel":
            closes_at = now_tr(datetime.combine(closes_date, closes_time))
        else:
            closes_at = _compute_closes_at(duration_choice)
        current_time = now_tr()
        if closes_at <= current_time:
            st.error(
                "Kapanış zamanı şu andan ileri olmalı. "
                f"Seçilen: {closes_at:%Y-%m-%d %H:%M}, şu an: {current_time:%Y-%m-%d %H:%M}."
            )
        else:
            try:
                with get_session() as s:
                    old_value = None
                    if late_scope == "Hafta geneli":
                        existing = s.get(LateWindowOverride, selected_week)
                        if existing is None:
                            override = LateWindowOverride(
                                week_iso=selected_week,
                                opened_by=admin_id,
                                closes_at=closes_at,
                                reason=(reason.strip() or None),
                            )
                            s.add(override)
                        else:
                            old_value = {
                                "closes_at": existing.closes_at.isoformat(),
                                "reason": existing.reason,
                            }
                            existing.opened_by = admin_id
                            existing.opened_at = now_tr()
                            existing.closes_at = closes_at
                            existing.reason = reason.strip() or None

                        audit_action = "late_window_open"
                        audit_entity = "late_window_override"
                        audit_new_value = {
                            "scope": "week",
                            "week_iso": selected_week,
                            "closes_at": closes_at.isoformat(),
                            "reason": reason.strip() or None,
                        }
                    else:
                        existing = s.execute(
                            select(LateUserWindowOverride).where(
                                LateUserWindowOverride.week_iso == selected_week,
                                LateUserWindowOverride.user_id == selected_late_user_id,
                                (
                                    LateUserWindowOverride.department_id.is_(None)
                                    if selected_late_department_id is None else
                                    LateUserWindowOverride.department_id == selected_late_department_id
                                ),
                            )
                        ).scalar_one_or_none()
                        if existing is None:
                            override = LateUserWindowOverride(
                                week_iso=selected_week,
                                user_id=selected_late_user_id,
                                department_id=selected_late_department_id,
                                opened_by=admin_id,
                                closes_at=closes_at,
                                reason=(reason.strip() or None),
                            )
                            s.add(override)
                        else:
                            old_value = {
                                "closes_at": existing.closes_at.isoformat(),
                                "reason": existing.reason,
                            }
                            existing.opened_by = admin_id
                            existing.opened_at = now_tr()
                            existing.closes_at = closes_at
                            existing.reason = reason.strip() or None

                        audit_action = "late_user_window_open"
                        audit_entity = "late_user_window_override"
                        audit_new_value = {
                            "scope": "user",
                            "week_iso": selected_week,
                            "user_id": selected_late_user_id,
                            "department_id": selected_late_department_id,
                            "closes_at": closes_at.isoformat(),
                            "reason": reason.strip() or None,
                        }

                    s.add(AuditLog(
                        user_id=admin_id,
                        action=audit_action,
                        entity_type=audit_entity,
                        entity_id=None,
                        old_value=old_value,
                        new_value=audit_new_value,
                    ))
                clear_cached_queries()
                if late_scope == "Hafta geneli":
                    queue_toast(f"{selected_week} için hafta geneli geç giriş penceresi açıldı.", icon="✅")
                else:
                    queue_toast(f"{selected_week} için kullanıcı özel geç giriş izni açıldı.", icon="✅")
                st.rerun()
            except Exception as exc:
                st.error(f"Hata: {exc}")

    st.divider()
    st.subheader("Açık / Geçmiş Pencereler")

    with get_session() as s:
        target_user_alias = aliased(User)
        opened_by_alias = aliased(User)
        overrides = list(s.execute(
            select(LateWindowOverride, User)
            .join(User, User.id == LateWindowOverride.opened_by)
            .order_by(LateWindowOverride.closes_at.desc())
        ).all())
        try:
            user_overrides = list(s.execute(
                select(LateUserWindowOverride, target_user_alias, opened_by_alias, Department, ProductionSite)
                .join(target_user_alias, target_user_alias.id == LateUserWindowOverride.user_id)
                .join(opened_by_alias, opened_by_alias.id == LateUserWindowOverride.opened_by)
                .outerjoin(Department, Department.id == LateUserWindowOverride.department_id)
                .outerjoin(ProductionSite, ProductionSite.id == Department.production_site_id)
                .order_by(LateUserWindowOverride.closes_at.desc())
            ).all())
        except SQLAlchemyError:
            user_overrides = []
            st.warning(
                "Kullanıcı özel geç giriş tablosu henüz veritabanında yok. "
                "sql/migrations/2026-05-05_late_user_window_overrides.sql dosyasındaki SQL'i Supabase'de çalıştırın."
            )

    if not overrides and not user_overrides:
        st.info("Henüz geç giriş penceresi yok.")
    else:
        rows = []
        current_time = now_tr()
        for override, opened_by in overrides:
            rows.append({
                "Kapsam": "Hafta geneli",
                "Hafta": override.week_iso,
                "Tarih Aralığı": format_week_human(override.week_iso),
                "Kullanıcı": "Tüm yetkili kullanıcılar",
                "Bölüm": "Tüm yetkili bölümler",
                "Durum": "Açık" if now_tr(override.closes_at) > current_time else "Kapandı",
                "Kapanış": now_tr(override.closes_at).strftime("%Y-%m-%d %H:%M"),
                "Açan": opened_by.full_name,
                "Açıklama": override.reason or "-",
            })
        for override, target_user, opened_by, dept, site in user_overrides:
            rows.append({
                "Kapsam": "Kullanıcı özel",
                "Hafta": override.week_iso,
                "Tarih Aralığı": format_week_human(override.week_iso),
                "Kullanıcı": target_user.full_name,
                "Bölüm": (
                    "Tüm yetkili bölümler"
                    if dept is None else
                    f"{site.name if site else '-'} — {dept.name}"
                ),
                "Durum": "Açık" if now_tr(override.closes_at) > current_time else "Kapandı",
                "Kapanış": now_tr(override.closes_at).strftime("%Y-%m-%d %H:%M"),
                "Açan": opened_by.full_name,
                "Açıklama": override.reason or "-",
            })
        st.dataframe(rows, use_container_width=True, hide_index=True)


# ---------------------------------------------------------------------------
# TAB 6 — SAYIM DÜZELTME
# ---------------------------------------------------------------------------
if _is_active("excel"):
    st.subheader("Excel İndir")
    st.caption(
        "Haftalık sayım verilerini Excel olarak indir. Tek bir hafta veya "
        "tüm haftaların verisini tek dosyada (pivot için uygun) alabilirsin."
    )

    with get_session() as _s:
        excel_known_weeks = list(_s.execute(
            select(CountSubmission.week_iso)
            .distinct()
            .order_by(CountSubmission.week_iso.desc())
        ).scalars())

    if not excel_known_weeks:
        st.info("Henüz indirilecek sayım kaydı yok.")
    else:
        excel_week = st.selectbox(
            "Hafta",
            excel_known_weeks,
            index=0,
            format_func=lambda w: f"{w} — {format_week_human(w)}",
            key="excel_week_select",
        )

        with get_session() as _s:
            excel_sub_count = _s.execute(
                select(func.count(CountSubmission.id))
                .where(CountSubmission.week_iso == excel_week)
            ).scalar_one()
            excel_late_count = _s.execute(
                select(func.count(CountSubmission.id)).where(
                    CountSubmission.week_iso == excel_week,
                    CountSubmission.status == "late_submitted",
                )
            ).scalar_one()

        excel_active_count = get_active_department_count()
        excel_missing = max(excel_active_count - excel_sub_count, 0)
        excel_pct = (
            excel_sub_count / excel_active_count * 100
            if excel_active_count else 0
        )

        st.markdown("#### Seçili Hafta Özeti")
        m1, m2, m3, m4 = st.columns(4)
        m1.metric("Giren Bölüm", f"{excel_sub_count} / {excel_active_count}")
        m2.metric("Eksik Bölüm", excel_missing)
        m3.metric("Tamamlanma", f"%{excel_pct:.0f}")
        m4.metric("Geç Girilen", excel_late_count)

        st.markdown("#### İndirme Seçenekleri")
        export_rows = get_week_export_rows(excel_week)
        # Tüm haftaların verisi: hem "Tüm Haftaları İndir" düğmesi hem de
        # seçili hafta dosyasındaki GRAFİKLER ve Üretim Yeri Karşılaştırma
        # sayfaları için gerekli. Bir kez çekip ikisinde de paylaşıyoruz.
        all_weeks_rows = get_all_weeks_export_rows()
        # Geçmiş (sistem öncesi) haftalar için elle girilmiş üretim yeri
        # toplamları; grafiklere folded ediliyor.
        manual_aggs = get_manual_site_aggregates()
        # Hedef vs Gerçekleşen sheet'i için: her hafta için o haftanın
        # Pazartesi'sinde geçerli hedefleri topla.
        _weeks_in_export = {
            r["Hafta"] for r in all_weeks_rows
            if r.get("Hafta")
        }
        # Hedef girilen ama sayimi olmayan haftalari da dahil et --
        # Karsilastirma sheet'inde bu haftalar icin tablo olusur, tesis
        # satirlari 0 olur ama Hedef Tonaj sutunu dolu gorunur.
        with get_session() as _s:
            _target_weeks = all_target_effective_weeks(_s)
            _weeks_in_export = sorted(_weeks_in_export | set(_target_weeks))
            excel_targets = get_targets_by_week_site(_s, _weeks_in_export)
            excel_site_labels = get_all_site_labels(_s)
            # Site oranlari: hedef konteyner adet hesabi icin (Excel'de
            # 'Hedef Konteyner' sutunu + grafik hedef cizgisi).
            excel_ratios = {
                sid: float(r) for sid, r in get_ratios_all(_s).items()
            }
        c1, c2 = st.columns(2)
        if export_rows:
            # Cache'li wrapper -- ayni parametrelerle 2. render'da bytes
            # hafizadan geliyor. Veri degistiginde clear_cached_queries
            # otomatik siliyor.
            week_bytes = get_week_excel_bytes(
                export_rows,
                excel_week,
                format_week_human(excel_week),
                all_weeks_rows,
                manual_aggs,
                excel_targets,
                excel_site_labels,
                excel_ratios,
            )
            c1.download_button(
                "Seçili Haftayı İndir",
                data=week_bytes,
                file_name=f"sayim_export_{excel_week}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                use_container_width=True,
                type="primary",
            )
        else:
            c1.info("Seçili hafta için kayıt yok.")

        if all_weeks_rows:
            today_str = now_tr().strftime("%Y-%m-%d")
            # Cache'li -- tum haftalar exceli long-format, agırlıklı
            # olarak DB verisi degismedikce ayni bytes doner.
            all_bytes = get_all_weeks_excel_bytes(all_weeks_rows)
            c2.download_button(
                f"Tüm Haftaları İndir ({len(all_weeks_rows)} satır)",
                data=all_bytes,
                file_name=f"sayim_export_tum_haftalar_{today_str}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                use_container_width=True,
                help="Tüm haftalardaki kayıtlar tek dosyada, long-format (pivot için uygun).",
            )
        else:
            c2.info("Tüm haftalar için kayıt yok.")


# ---------------------------------------------------------------------------
# TAB — SAYIM KAPAT (closed weeks / holidays)
# ---------------------------------------------------------------------------
if _is_active("closed"):
    st.subheader("Sayım Kapat")
    st.caption(
        "Bayram veya tatil gibi sebeplerle sayım beklenmeyen haftaları "
        "kapat. Kapalı haftalar kullanıcılara giriş formunda kapalı görünür, "
        "varsa mevcut kayıtları silinir, analiz ve grafiklerde tamamen "
        "yok sayılır."
    )

    with get_session() as s:
        closed_known = list(s.execute(
            select(ClosedWeek.week_iso).order_by(ClosedWeek.week_iso.desc())
        ).scalars())
    # Yakın 12 hafta + zaten kapalı olanları seçenek olarak göster.
    closed_options = _merge_week_options(
        _recent_week_options(12), closed_known
    )

    closed_target_week = st.selectbox(
        "Kapatılacak / yönetilecek hafta",
        closed_options,
        index=0,
        format_func=lambda w: f"{w} — {format_week_human(w)}",
        key="closed_target_week",
    )

    with get_session() as s:
        already_closed = s.get(ClosedWeek, closed_target_week)
        existing_sub_count = s.execute(
            select(func.count(CountSubmission.id)).where(
                CountSubmission.week_iso == closed_target_week
            )
        ).scalar_one()

    if already_closed is not None:
        with get_session() as s:
            closer = s.get(User, already_closed.closed_by)
            closer_name = closer.full_name if closer else "—"
        st.success(
            f"Bu hafta **kapalı**. Sebep: "
            f"**{already_closed.reason or '—'}** · "
            f"Kapatan: **{closer_name}** · "
            f"Kapatılma: **{now_tr(already_closed.closed_at):%Y-%m-%d %H:%M}**"
        )
        if st.button(
            "Bu Haftayı Tekrar Aç",
            key=f"reopen_{closed_target_week}",
            use_container_width=True,
        ):
            try:
                with get_session() as s:
                    row = s.get(ClosedWeek, closed_target_week)
                    if row is not None:
                        old_value = {
                            "week_iso": row.week_iso,
                            "reason": row.reason,
                            "closed_by": row.closed_by,
                            "closed_at": row.closed_at.isoformat(),
                        }
                        s.delete(row)
                        s.add(AuditLog(
                            user_id=admin_id,
                            action="week_reopen",
                            entity_type="closed_week",
                            entity_id=None,
                            old_value=old_value,
                            new_value={"week_iso": closed_target_week},
                        ))
                clear_cached_queries()
                queue_toast(
                    f"{closed_target_week} haftası tekrar açıldı.", icon="✅"
                )
                st.rerun()
            except Exception as exc:
                st.error(f"Hata: {exc}")
    else:
        # Doğrudan widget'lar (form içinde değil) — disabled gymnastics
        # yapmıyoruz; buton hep aktif, validation tıklamada.
        close_reason = st.text_input(
            "Sebep (opsiyonel)",
            placeholder="örn. Ramazan Bayramı 2. günü",
            key=f"close_reason_{closed_target_week}",
        )
        if existing_sub_count > 0:
            st.warning(
                f"Bu haftada **{existing_sub_count}** sayım kaydı var. "
                "Kapatırsan hepsi silinir. Devam etmek için aşağıya "
                "`ONAYLIYORUM` yazıp butona bas."
            )
            close_confirm = st.text_input(
                "Silme onayı",
                key=f"close_confirm_{closed_target_week}",
            )
            close_label = f"Kapat ve {existing_sub_count} Kaydı Sil"
        else:
            close_confirm = "ONAYLIYORUM"  # nothing to delete
            close_label = "Bu Haftayı Kapat"

        close_submitted = st.button(
            close_label,
            key=f"close_submit_{closed_target_week}",
            use_container_width=True,
            type="primary",
        )

        # Validation runs on click; button stays enabled so Streamlit's
        # text_input "Enter to commit" gotcha doesn't block the admin.
        if close_submitted and (
            existing_sub_count == 0
            or st.session_state.get(
                f"close_confirm_{closed_target_week}", ""
            ).strip() == "ONAYLIYORUM"
        ):
            try:
                with get_session() as s:
                    # Var olan kayıtları topla (audit için), sil
                    submissions_to_delete = list(s.execute(
                        select(CountSubmission)
                        .options(selectinload(CountSubmission.details))
                        .where(CountSubmission.week_iso == closed_target_week)
                    ).scalars())

                    deleted_ids = [sub.id for sub in submissions_to_delete]
                    for sub in submissions_to_delete:
                        s.delete(sub)

                    s.add(ClosedWeek(
                        week_iso=closed_target_week,
                        reason=(close_reason.strip() or None),
                        closed_by=admin_id,
                    ))

                    s.add(AuditLog(
                        user_id=admin_id,
                        action="week_close",
                        entity_type="closed_week",
                        entity_id=None,
                        old_value={
                            "deleted_submission_ids": deleted_ids,
                            "deleted_submission_count": len(deleted_ids),
                        } if deleted_ids else None,
                        new_value={
                            "week_iso": closed_target_week,
                            "reason": close_reason.strip() or None,
                        },
                    ))
                clear_cached_queries()
                if deleted_ids:
                    queue_toast(
                        f"{closed_target_week} kapatıldı; "
                        f"{len(deleted_ids)} kayıt silindi.",
                        icon="✅",
                    )
                else:
                    queue_toast(
                        f"{closed_target_week} kapatıldı.", icon="✅"
                    )
                st.rerun()
            except Exception as exc:
                st.error(f"Hata: {exc}")
        elif close_submitted:
            # Buton basıldı ama onay metni eşleşmedi.
            st.error(
                "Onay metni eşleşmedi. Lütfen 'Silme onayı' kutusuna "
                "tam olarak `ONAYLIYORUM` yazıp Enter'a basın, sonra "
                "tekrar deneyin."
            )

    # Tüm kapalı haftaların listesi
    st.markdown("#### Kapalı Haftalar")
    with get_session() as s:
        closed_rows = list(s.execute(
            select(ClosedWeek, User)
            .join(User, User.id == ClosedWeek.closed_by)
            .order_by(ClosedWeek.week_iso.desc())
        ).all())

    if not closed_rows:
        st.info("Henüz kapatılmış hafta yok.")
    else:
        st.dataframe(
            [
                {
                    "Hafta": cw.week_iso,
                    "Tarih Aralığı": format_week_human(cw.week_iso),
                    "Sebep": cw.reason or "—",
                    "Kapatan": closer_user.full_name,
                    "Kapatılma": now_tr(cw.closed_at).strftime(
                        "%Y-%m-%d %H:%M"
                    ),
                }
                for cw, closer_user in closed_rows
            ],
            use_container_width=True,
            hide_index=True,
        )


# ---------------------------------------------------------------------------
# TAB — GEÇMİŞ VERİ (manual site aggregates for pre-system weeks)
# ---------------------------------------------------------------------------
if _is_active("manual"):
    st.subheader("Geçmiş Veri Girişi")
    st.caption(
        "Sistem öncesi manuel sayılan haftalar için üretim yeri bazlı "
        "Boş ve Dolu toplamlarını gir. Bu veri grafiklerde tarihsel "
        "karşılaştırma amaçlı kullanılır; renk ve bölüm detayı "
        "gerektirmez."
    )

    manual_week = st.text_input(
        "Hafta (YYYY-Wnn formatında, örn. 2026-W17)",
        key="manual_week_input",
        placeholder="2026-W17",
    )
    manual_week = manual_week.strip()

    if not manual_week:
        st.info("Devam etmek için hafta kodu gir (örn. `2026-W17`).")
    elif not (
        len(manual_week) == 8
        and manual_week[4:6] == "-W"
        and manual_week[:4].isdigit()
        and manual_week[6:].isdigit()
    ):
        st.error("Geçersiz format. Örnek: `2026-W17`")
    else:
        with get_session() as s:
            manual_sites = list(s.execute(
                select(ProductionSite)
                .where(ProductionSite.is_active.is_(True))
                .order_by(ProductionSite.name)
            ).scalars())
            try:
                existing_map = {
                    m.site_id: m for m in s.execute(
                        select(ManualSiteAggregate)
                        .where(ManualSiteAggregate.week_iso == manual_week)
                    ).scalars()
                }
            except Exception:
                existing_map = {}
                st.warning(
                    "`manual_site_aggregates` tablosu henüz Supabase'de "
                    "oluşturulmamış. SQL migration "
                    "`sql/migrations/2026-06-01_manual_site_aggregates.sql` "
                    "dosyasını çalıştırın."
                )

        st.markdown(
            f"#### {manual_week} — Üretim Yeri Bazlı Toplam Değerler"
        )
        st.caption(
            "Her satırda Boş ve Dolu değerlerini gir. Boş bırakılan ya da "
            "ikisi de sıfır olan satırlar kaydedilmez."
        )

        manual_inputs: dict[int, tuple[int, int]] = {}
        for site in manual_sites:
            ex = existing_map.get(site.id)
            ex_empty = int(ex.empty_total) if ex else 0
            ex_full = int(ex.full_total) if ex else 0

            cols = st.columns([3, 2, 2])
            cols[0].markdown(f"**{site.name}**")
            empty_val = cols[1].number_input(
                "Boş",
                min_value=0, step=1, value=ex_empty,
                key=f"manual_empty_{manual_week}_{site.id}",
                label_visibility="collapsed",
            )
            full_val = cols[2].number_input(
                "Dolu",
                min_value=0, step=1, value=ex_full,
                key=f"manual_full_{manual_week}_{site.id}",
                label_visibility="collapsed",
            )
            manual_inputs[site.id] = (int(empty_val), int(full_val))

        col_save, col_clear = st.columns([3, 1])
        save_clicked = col_save.button(
            "Kaydet",
            key=f"manual_save_{manual_week}",
            use_container_width=True,
            type="primary",
        )
        clear_clicked = col_clear.button(
            "Bu Haftayı Sil",
            key=f"manual_clear_{manual_week}",
            use_container_width=True,
            disabled=not existing_map,
        )

        if save_clicked:
            try:
                touched = 0
                with get_session() as s:
                    for site_id, (empty, full) in manual_inputs.items():
                        existing = s.execute(
                            select(ManualSiteAggregate).where(
                                ManualSiteAggregate.week_iso == manual_week,
                                ManualSiteAggregate.site_id == site_id,
                            )
                        ).scalar_one_or_none()

                        if empty == 0 and full == 0:
                            # Sıfır satırları kaydetme; varsa sil.
                            if existing is not None:
                                s.delete(existing)
                                touched += 1
                            continue

                        if existing is None:
                            s.add(ManualSiteAggregate(
                                week_iso=manual_week,
                                site_id=site_id,
                                empty_total=empty,
                                full_total=full,
                                created_by=admin_id,
                            ))
                            touched += 1
                        elif (
                            existing.empty_total != empty
                            or existing.full_total != full
                        ):
                            existing.empty_total = empty
                            existing.full_total = full
                            touched += 1

                    s.add(AuditLog(
                        user_id=admin_id,
                        action="manual_data_save",
                        entity_type="manual_site_aggregate",
                        entity_id=None,
                        old_value=None,
                        new_value={
                            "week_iso": manual_week,
                            "rows_touched": touched,
                        },
                    ))
                clear_cached_queries()
                queue_toast(
                    f"{manual_week} manuel verisi kaydedildi "
                    f"({touched} satır değişti).",
                    icon="✅",
                )
                st.rerun()
            except Exception as exc:
                st.error(f"Hata: {exc}")

        if clear_clicked:
            try:
                deleted = 0
                with get_session() as s:
                    rows = list(s.execute(
                        select(ManualSiteAggregate).where(
                            ManualSiteAggregate.week_iso == manual_week
                        )
                    ).scalars())
                    deleted = len(rows)
                    for r in rows:
                        s.delete(r)
                    s.add(AuditLog(
                        user_id=admin_id,
                        action="manual_data_delete",
                        entity_type="manual_site_aggregate",
                        entity_id=None,
                        old_value={
                            "week_iso": manual_week,
                            "deleted_count": deleted,
                        },
                        new_value=None,
                    ))
                clear_cached_queries()
                queue_toast(
                    f"{manual_week} manuel verisi silindi "
                    f"({deleted} satır).",
                    icon="✅",
                )
                st.rerun()
            except Exception as exc:
                st.error(f"Hata: {exc}")

    # Mevcut tüm haftalardaki manuel veri listesi
    st.markdown("#### Mevcut Manuel Veri")
    try:
        with get_session() as s:
            all_manual = list(s.execute(
                select(
                    ManualSiteAggregate.week_iso,
                    func.count(ManualSiteAggregate.id).label("site_count"),
                    func.sum(ManualSiteAggregate.empty_total).label("total_empty"),
                    func.sum(ManualSiteAggregate.full_total).label("total_full"),
                )
                .group_by(ManualSiteAggregate.week_iso)
                .order_by(ManualSiteAggregate.week_iso.desc())
            ).all())
    except Exception:
        all_manual = []

    if not all_manual:
        st.info("Henüz manuel veri yok.")
    else:
        st.dataframe(
            [
                {
                    "Hafta": r.week_iso,
                    "Üretim Yeri Sayısı": int(r.site_count),
                    "Toplam Boş": int(r.total_empty or 0),
                    "Toplam Dolu": int(r.total_full or 0),
                }
                for r in all_manual
            ],
            use_container_width=True,
            hide_index=True,
        )


if _is_active("override"):
    st.subheader("Sayım Düzeltme")
    st.caption("Pencere kapandıktan sonra hatalı sayımı yönetici olarak düzenle veya sil.")

    with get_session() as s:
        override_weeks = list(s.execute(
            select(CountSubmission.week_iso)
            .distinct()
            .order_by(CountSubmission.week_iso.desc())
        ).scalars())
        override_weeks = _merge_week_options(_recent_week_options(12), override_weeks)

        override_depts = list(s.execute(
            select(Department, ProductionSite)
            .join(ProductionSite, Department.production_site_id == ProductionSite.id)
            .where(Department.is_active.is_(True))
            .order_by(ProductionSite.name, Department.name)
        ).all())

        override_colors = list(s.execute(
            select(Color)
            .where(Color.is_active.is_(True))
            .order_by(Color.sort_order, Color.id)
        ).scalars())

    if not override_depts or not override_colors:
        st.info("Aktif bölüm veya renk bulunamadı.")
    else:
        override_week = st.selectbox(
            "Düzeltilecek hafta",
            override_weeks,
            index=0,
            format_func=lambda w: f"{w} — {format_week_human(w)}",
            key="override_week",
        )

        with get_session() as s:
            week_submission_count = s.execute(
                select(func.count(CountSubmission.id)).where(
                    CountSubmission.week_iso == override_week
                )
            ).scalar_one()
            late_submission_count = s.execute(
                select(func.count(CountSubmission.id)).where(
                    CountSubmission.week_iso == override_week,
                    CountSubmission.status == "late_submitted",
                )
            ).scalar_one()

        active_department_count = get_active_department_count()

        # Excel indirme + haftalık özet artık ayrı bir "Excel İndir" sekmesinde.
        # Burada sadece bölüm-bazlı override işlemleri kalıyor.

        with st.expander("Seçili Haftanın Tüm Sayımlarını Sil", expanded=False):
            st.warning(
                f"Bu işlem **{override_week} — {format_week_human(override_week)}** haftasına ait "
                f"tüm sayım kayıtlarını siler. Silinecek kayıt sayısı: **{week_submission_count}**."
            )
            bulk_confirm = st.text_input(
                "Silmek için ONAYLIYORUM yaz",
                key=f"bulk_delete_confirm_{override_week}",
            )
            bulk_delete_clicked = st.button(
                "Bu Haftadaki Tüm Sayımları Sil",
                key=f"bulk_delete_week_{override_week}",
                use_container_width=True,
                disabled=(week_submission_count == 0 or bulk_confirm != "ONAYLIYORUM"),
            )

            if bulk_delete_clicked:
                try:
                    with get_session() as s:
                        submissions = list(s.execute(
                            select(CountSubmission)
                            .options(selectinload(CountSubmission.details))
                            .where(CountSubmission.week_iso == override_week)
                        ).scalars())

                        old_value = {
                            "week_iso": override_week,
                            "deleted_count": len(submissions),
                            "submission_ids": [sub.id for sub in submissions],
                            "department_ids": [sub.department_id for sub in submissions],
                        }
                        for sub in submissions:
                            s.delete(sub)

                        s.add(AuditLog(
                            user_id=admin_id,
                            action="bulk_submission_delete",
                            entity_type="count_submission",
                            entity_id=None,
                            old_value=old_value,
                            new_value={
                                "week_iso": override_week,
                                "reason": "admin_deleted_entire_week_from_correction_panel",
                            },
                        ))
                    clear_cached_queries()
                    queue_toast(f"{override_week} haftasındaki {len(submissions)} sayım kaydı silindi.", icon="✅")
                    st.rerun()
                except Exception as exc:
                    st.error(f"Hata: {exc}")

        dept_options = {
            f"{site.name} — {dept.name}": dept.id for dept, site in override_depts
        }
        override_dept_label = st.selectbox(
            "Bölüm",
            list(dept_options.keys()),
            key="override_dept",
        )
        override_dept_id = dept_options[override_dept_label]

        with get_session() as s:
            existing_sub = s.execute(
                select(CountSubmission).where(
                    CountSubmission.department_id == override_dept_id,
                    CountSubmission.week_iso == override_week,
                )
            ).scalar_one_or_none()
            existing_details = {
                detail.color_id: detail
                for detail in (existing_sub.details if existing_sub else [])
            }

        if existing_sub is None:
            st.warning("Bu bölüm/hafta için kayıt yok. Kaydederseniz yeni admin override kaydı oluşur.")
        else:
            st.info(f"Mevcut kayıt durumu: {existing_sub.status}. Kaydetmek eski değerlerin üstüne yazar.")
            if st.button("Bu Sayım Kaydını Sil", key="delete_submission", use_container_width=True):
                try:
                    with get_session() as s:
                        sub = s.execute(
                            select(CountSubmission)
                            .options(selectinload(CountSubmission.details))
                            .where(
                                CountSubmission.department_id == override_dept_id,
                                CountSubmission.week_iso == override_week,
                            )
                        ).scalar_one_or_none()
                        if sub is None:
                            st.info("Silinecek sayım kaydı bulunamadı.")
                        else:
                            old_value = {
                                "week_iso": sub.week_iso,
                                "department_id": sub.department_id,
                                "status": sub.status,
                                "actual_tonnage": float(sub.actual_tonnage) if sub.actual_tonnage else None,
                                "details": {
                                    str(detail.color_id): {
                                        "empty": detail.empty_count,
                                        "full": detail.full_count,
                                        "kanban": detail.kanban_count,
                                        "scrap": detail.scrap_count,
                                        "wip": detail.wip_count,
                                    }
                                    for detail in sub.details
                                },
                            }
                            s.delete(sub)
                            s.add(AuditLog(
                                user_id=admin_id,
                                action="admin_submission_delete",
                                entity_type="count_submission",
                                entity_id=sub.id,
                                old_value=old_value,
                                new_value={
                                    "reason": "admin_deleted_from_override_panel",
                                    "week_iso": override_week,
                                    "department_id": override_dept_id,
                                },
                            ))
                    clear_cached_queries()
                    queue_toast("Sayım kaydı silindi.", icon="✅")
                    st.rerun()
                except Exception as exc:
                    st.error(f"Hata: {exc}")

        # Widget keys must change when (week, department) changes — see
        # the same fix in pages/01_sayim_girisi.py for full reasoning.
        override_scope = f"{override_dept_id}_{override_week}"

        with st.form(f"admin_override_form_{override_scope}"):
            override_tonnage = st.number_input(
                "Gerçekleşen tonaj (ton)",
                min_value=0.0,
                value=float(existing_sub.actual_tonnage) if existing_sub and existing_sub.actual_tonnage else 0.0,
                step=0.1,
                format="%.2f",
                key=f"override_tonnage_{override_scope}",
            )
            override_reason = st.text_area(
                "Düzeltme nedeni",
                placeholder="Örn. kullanıcı yanlış renk sayısı girdi",
                key=f"override_reason_{override_scope}",
            )

            h1, h2, h3, h4, h5, h6 = st.columns([2, 1, 1, 1, 1, 1])
            h1.markdown("**Renk**")
            h2.markdown("**Boş**")
            h3.markdown("**Proseste**")
            h4.markdown("**Dolu**")
            h5.markdown("**Kanban**")
            h6.markdown("**Hurda**")

            override_counts: dict[int, dict[str, int]] = {}
            for color in override_colors:
                previous = existing_details.get(color.id)
                c1, c2, c3, c4, c5, c6 = st.columns([2, 1, 1, 1, 1, 1])
                c1.write(color.name)
                empty_value = c2.number_input(
                    f"{color.name} — Boş",
                    key=f"override_empty_{override_scope}_{color.id}",
                    min_value=0,
                    value=previous.empty_count if previous else 0,
                    step=1,
                    label_visibility="collapsed",
                )
                wip_value = c3.number_input(
                    f"{color.name} — Proseste",
                    key=f"override_wip_{override_scope}_{color.id}",
                    min_value=0,
                    value=previous.wip_count if previous else 0,
                    step=1,
                    label_visibility="collapsed",
                )
                full_value = c4.number_input(
                    f"{color.name} — Dolu",
                    key=f"override_full_{override_scope}_{color.id}",
                    min_value=0,
                    value=previous.full_count if previous else 0,
                    step=1,
                    label_visibility="collapsed",
                )
                kanban_value = c5.number_input(
                    f"{color.name} — Kanban",
                    key=f"override_kanban_{override_scope}_{color.id}",
                    min_value=0,
                    value=previous.kanban_count if previous else 0,
                    step=1,
                    label_visibility="collapsed",
                )
                scrap_value = c6.number_input(
                    f"{color.name} — Hurda",
                    key=f"override_scrap_{override_scope}_{color.id}",
                    min_value=0,
                    value=previous.scrap_count if previous else 0,
                    step=1,
                    label_visibility="collapsed",
                )
                override_counts[color.id] = {
                    "empty": int(empty_value),
                    "wip": int(wip_value),
                    "full": int(full_value),
                    "kanban": int(kanban_value),
                    "scrap": int(scrap_value),
                }

            override_clicked = st.form_submit_button(
                "Düzeltmeyi Kaydet",
                use_container_width=True,
                type="primary",
            )

        if override_clicked:
            errors = []
            for color in override_colors:
                values = override_counts[color.id]
                if values["kanban"] > values["full"]:
                    errors.append(
                        f"{color.name}: kanban ({values['kanban']}) dolu ({values['full']}) değerinden büyük olamaz."
                    )

            if errors:
                for error in errors:
                    st.error(error)
            elif not override_reason.strip():
                st.error("Düzeltme nedeni zorunlu.")
            else:
                try:
                    with get_session() as s:
                        # Eski kaydı SELECT FOR UPDATE ile kilitle —
                        # admin override ile kullanıcı submit'i çakışırsa
                        # yarış koşulu olmasın.
                        sub = s.execute(
                            select(CountSubmission)
                            .where(
                                CountSubmission.department_id == override_dept_id,
                                CountSubmission.week_iso == override_week,
                            )
                            .with_for_update()
                        ).scalar_one_or_none()

                        old_value = None
                        if sub is not None:
                            old_value = {
                                "status": sub.status,
                                "actual_tonnage": float(sub.actual_tonnage) if sub.actual_tonnage else None,
                                "details": {
                                    str(detail.color_id): {
                                        "empty": detail.empty_count,
                                        "full": detail.full_count,
                                        "kanban": detail.kanban_count,
                                        "scrap": detail.scrap_count,
                                        "wip": detail.wip_count,
                                    }
                                    for detail in sub.details
                                },
                            }

                        now_value = now_tr()
                        new_tonnage_dec = Decimal(str(override_tonnage)).quantize(Decimal("0.01"))

                        # PostgreSQL native UPSERT — atomik, race-free.
                        sub_stmt = (
                            pg_insert(CountSubmission.__table__)
                            .values(
                                department_id=override_dept_id,
                                user_id=admin_id,
                                week_iso=override_week,
                                count_date=now_value.date(),
                                count_time=now_value.time().replace(microsecond=0),
                                actual_tonnage=new_tonnage_dec,
                                status="submitted",
                                submitted_at=now_value,
                            )
                            .on_conflict_do_update(
                                index_elements=["department_id", "week_iso"],
                                set_={
                                    "user_id": admin_id,
                                    "actual_tonnage": new_tonnage_dec,
                                    "status": "submitted",
                                    "submitted_at": now_value,
                                },
                            )
                            .returning(CountSubmission.__table__.c.id)
                        )
                        sub_id = s.execute(sub_stmt).scalar_one()

                        # Detayları replace et — atomik transaction içinde.
                        s.execute(
                            delete(CountDetail).where(CountDetail.submission_id == sub_id)
                        )
                        s.execute(
                            CountDetail.__table__.insert(),
                            [
                                {
                                    "submission_id": sub_id,
                                    "color_id": color_id,
                                    "empty_count": values["empty"],
                                    "full_count": values["full"],
                                    "kanban_count": values["kanban"],
                                    "scrap_count": values["scrap"],
                                    "wip_count": values["wip"],
                                }
                                for color_id, values in override_counts.items()
                            ],
                        )

                        s.add(AuditLog(
                            user_id=admin_id,
                            action="admin_override",
                            entity_type="count_submission",
                            entity_id=sub_id,
                            old_value=old_value,
                            new_value={
                                "week_iso": override_week,
                                "department_id": override_dept_id,
                                "status": "submitted",
                                "actual_tonnage": float(override_tonnage),
                                "reason": override_reason.strip(),
                                "details": {
                                    str(color_id): values
                                    for color_id, values in override_counts.items()
                                },
                            },
                        ))
                    clear_cached_queries()
                    queue_toast("Admin override kaydedildi.", icon="✅")
                    st.rerun()
                except Exception as exc:
                    st.error(f"Hata: {exc}")


# ---------------------------------------------------------------------------
# TAB 8 — TEST VERİSİ SIFIRLAMA
# ---------------------------------------------------------------------------
if _is_active("test_reset"):
    st.subheader("Test Verisini Sıfırla")
    st.caption(
        "Test sırasında üretilen sayım kayıtlarını ve transactional audit "
        "log'u kalıcı olarak siler. Master data (kullanıcılar, bölümler, "
        "renkler) korunur. İki aşamalı onay gerekiyor."
    )
    st.warning(
        "Bu işlem **tüm sayım kayıtlarını, sayım detaylarını, geç giriş "
        "pencerelerini ve transactional audit log girdilerini kalıcı "
        "olarak siler.** Master data (kullanıcılar, bölümler, renkler, "
        "üretim yerleri) korunur."
    )

    # Önce kullanıcıya silinecekleri özetle
    with get_session() as s:
        n_subs = s.execute(select(func.count(CountSubmission.id))).scalar_one()
        n_details = s.execute(select(func.count(CountDetail.id))).scalar_one()
        n_late = s.execute(select(func.count(LateWindowOverride.week_iso))).scalar_one()
        n_late_user = s.execute(select(func.count(LateUserWindowOverride.id))).scalar_one()
        n_audit_tx = s.execute(
            select(func.count(AuditLog.id)).where(
                AuditLog.action.in_([
                    # Sayım yaşam döngüsü
                    "count_submit", "count_update",
                    "admin_submission_delete", "bulk_submission_delete",
                    "admin_override",
                    # Geç giriş yönetimi
                    "late_window_open", "late_window_close",
                    "late_user_window_open", "late_user_window_close",
                    # Oturum
                    "login_success", "login_failed", "logout",
                ])
            )
        ).scalar_one()
        n_users = s.execute(select(func.count(User.id))).scalar_one()
        n_depts = s.execute(select(func.count(Department.id))).scalar_one()

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Sayım Kayıtları", n_subs)
    c2.metric("Sayım Detayları", n_details)
    c3.metric("Geç Giriş Pencereleri", n_late + n_late_user)
    c4.metric("Audit (transactional)", n_audit_tx)

    st.markdown(
        f"<small style='color:var(--text-muted);'>Korunacak: "
        f"<b>{n_users}</b> kullanıcı, <b>{n_depts}</b> bölüm, "
        f"6 renk, 11 üretim yeri.</small>",
        unsafe_allow_html=True,
    )

    st.divider()

    # Onay zinciri: ONAYLIYORUM yaz + checkbox + buton
    confirm_text = st.text_input(
        "Silmek için ONAYLIYORUM yaz",
        key="test_reset_confirm_text",
        placeholder="ONAYLIYORUM",
    )
    confirm_check = st.checkbox(
        "Master data'nın korunacağını ve geri dönüşü olmadığını anladım.",
        key="test_reset_confirm_check",
    )
    do_wipe = st.button(
        "TÜM TEST VERİSİNİ KALICI OLARAK SİL",
        key="test_reset_button",
        use_container_width=True,
        type="primary",
        disabled=(confirm_text != "ONAYLIYORUM") or (not confirm_check),
    )

    if do_wipe:
        try:
            with get_session() as s:
                # Sayım detaylarını CASCADE ile siliyoruz
                deleted_details = s.execute(
                    CountDetail.__table__.delete()
                ).rowcount
                deleted_subs = s.execute(
                    CountSubmission.__table__.delete()
                ).rowcount
                deleted_late = s.execute(
                    LateWindowOverride.__table__.delete()
                ).rowcount
                deleted_late_user = s.execute(
                    LateUserWindowOverride.__table__.delete()
                ).rowcount
                deleted_audit = s.execute(
                    AuditLog.__table__.delete().where(
                        AuditLog.action.in_([
                            "count_submit", "count_update", "count_delete",
                            "count_admin_override", "count_bulk_delete",
                            "late_window_open", "late_window_close",
                            "late_user_window_open", "late_user_window_close",
                            "login_success", "login_failed", "logout",
                        ])
                    )
                ).rowcount
                # Sıfırlama işleminin kendisini audit log'a yaz (kalıcı).
                s.add(AuditLog(
                    user_id=admin_id,
                    action="test_data_wipe",
                    entity_type="system",
                    new_value={
                        "deleted_submissions": deleted_subs,
                        "deleted_details": deleted_details,
                        "deleted_late_overrides": deleted_late + deleted_late_user,
                        "deleted_audit_rows": deleted_audit,
                        "app_env": _settings.app_env,
                    },
                ))
            clear_cached_queries()
            queue_toast(
                f"Sıfırlama tamam. Silinen: {deleted_subs} sayım, "
                f"{deleted_details} detay, {deleted_late + deleted_late_user} "
                f"geç giriş penceresi, {deleted_audit} audit satırı.",
                icon="✅",
            )
        except Exception as exc:
            st.error(f"Hata: {exc}")


timer.finish()
