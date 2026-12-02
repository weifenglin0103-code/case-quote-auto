"""登入、註冊與帳號開通畫面（Streamlit）。帳號規則在 casemgr/auth.py。"""
from __future__ import annotations

from typing import Optional

import streamlit as st

from . import auth as A
from .cases import CaseError
from .runtime import registration_open

_VIEW = "auth_view"
_FLASH = "auth_flash"
_ADMIN_SESSION = "admin_portal_authenticated"

_ENTRY_STYLE = """
<style>
.st-key-auth_entry {
    max-width: 64rem;
    margin-inline: auto;
}
.st-key-auth_entry .st-key-auth_hero {
    padding: clamp(1.65rem, 5vw, 3.6rem);
    border: 1px solid #224958;
    border-radius: 1.5rem;
    background:
        radial-gradient(ellipse at top right, #205054 0%, transparent 58%),
        linear-gradient(140deg, #101e32, #142e43);
}
.st-key-auth_hero h1, .st-key-auth_hero strong { color: #f8fafc; }
.st-key-auth_hero h1 { font-size: clamp(2rem, 5vw, 3.5rem); }
.st-key-auth_hero p { color: #c5dcdf; }
.st-key-auth_entry .st-key-auth_employee,
.st-key-auth_entry .st-key-auth_panel {
    padding: clamp(1rem, 3.2vw, 1.75rem);
    border: 1px solid #dce5ec;
    border-radius: 1rem;
    background: #fff;
    box-shadow: 0 8px 24px rgba(23, 43, 61, .06);
}
.st-key-auth_entry .st-key-auth_employee { border-top: 3px solid #17867a; }
.st-key-auth_entry .st-key-auth_panel {
    width: 100%;
    max-width: 39rem;
    margin-inline: auto;
}
.st-key-auth_entry .st-key-auth_console {
    padding-block: 0.25rem;
}
@media (max-width: 700px) {
    .st-key-auth_employee [data-testid="stHorizontalBlock"] {
        flex-wrap: wrap;
    }
    .st-key-auth_employee [data-testid="stHorizontalBlock"] > div {
        flex-basis: 100%;
        min-width: 0;
    }
}
</style>
"""


def _go(view: str) -> None:
    """切換員工入口畫面並清除設定管理的驗證。"""
    st.session_state[_VIEW] = view
    st.session_state.pop("admin", None)


def render(conn, tenants: list[dict]) -> None:
    """企業員工登入與申請。"""
    view = st.session_state.get(_VIEW, "home")
    st.markdown(_ENTRY_STYLE, unsafe_allow_html=True)
    with st.container(key="auth_entry"):
        if view == "home":
            _home(registration_open())
            return
        flash = st.session_state.pop(_FLASH, None)
        if flash:
            st.success(flash)
        with st.container(key="auth_panel"):
            st.caption("千早數位集團 · 業務案件管理")
            if view == "register":
                _register(conn, tenants, registration_open())
            else:
                _login(conn, tenants, registration_open())


def _home(register_open: bool) -> None:
    with st.container(key="auth_hero"):
        st.markdown("**千早數位集團**")
        st.title("業務案件管理")
        st.markdown("管理客戶需求、報價與簽核進度。")
    with st.container(key="auth_employee"):
        st.subheader("試用企業同仁")
        st.write("登入公司工作區，處理案件與報價。")
        if register_open:
            login, register = st.columns(2)
            login.button("員工登入", type="primary", width="stretch", on_click=_go, args=("login",))
            register.button("申請員工帳號", width="stretch", on_click=_go, args=("register",))
        else:
            st.button("員工登入", type="primary", width="stretch", on_click=_go, args=("login",))


def _login(conn, tenants: list[dict], register_open: bool) -> None:
    st.header("員工登入")
    with st.form("login", border=False):
        username = st.text_input("帳號")
        password = st.text_input("密碼", type="password")
        submitted = st.form_submit_button("登入", type="primary", use_container_width=True)
    if submitted:
        try:
            user = A.authenticate(conn, username, password)
            if user["tenant_id"] not in {t["id"] for t in tenants}:
                raise CaseError("此帳號所屬的公司已不在試用名單，請洽系統管理者。")
            st.session_state["user"] = user
            st.session_state.pop("admin", None)
            st.rerun()
        except CaseError as e:
            st.error(str(e))
    st.caption("忘記密碼？請聯絡千早數位管理者，協助你重新申請帳號。")
    if register_open:
        back, register = st.columns(2)
        back.button("返回入口", on_click=_go, args=("home",))
        register.button("申請員工帳號", on_click=_go, args=("register",))
    else:
        st.button("返回入口", on_click=_go, args=("home",))


def _register(conn, tenants: list[dict], register_open: bool) -> None:
    st.header("申請員工帳號")
    if not register_open:   # 伺服器端 A.register 也會拒絕，這裡只是不顯示表單
        st.info(A.REGISTRATION_CLOSED + "。")
        st.button("返回入口", on_click=_go, args=("home",))
        return
    st.caption("請填寫公司登記的姓名。千早數位管理者確認並開通後，即可使用員工帳號登入。")
    if not tenants:
        st.warning("目前沒有試用公司。")
    else:
        companies = {tenant["id"]: tenant["name"] for tenant in tenants}
        tenant_id = st.selectbox("公司", list(companies), format_func=companies.__getitem__, key="reg_tenant")
        has_staff = conn.execute(
            "SELECT 1 FROM staff WHERE tenant_id=? AND active=1 LIMIT 1", (tenant_id,)).fetchone()
        if not has_staff:
            st.warning("此公司的人員名單待提供，暫時無法註冊。請系統管理者在「試用客戶設定.xlsx」的「人員」分頁填入。")
        else:
            with st.form("register", border=False):
                name = st.text_input("姓名", key=f"reg_name_{tenant_id}").strip()
                username = st.text_input("帳號", help="3 到 32 個字元：英文字母、數字、底線、點或減號；不分大小寫")
                password = st.text_input("密碼", type="password", help=f"至少 {A.MIN_PASSWORD_LEN} 個字元")
                again = st.text_input("再輸入一次密碼", type="password")
                submitted = st.form_submit_button("送出開通申請", type="primary", use_container_width=True)
            if submitted:
                try:
                    if not name:
                        raise CaseError("請輸入你的姓名")
                    if password != again:
                        raise CaseError("兩次輸入的密碼不一致")
                    st.session_state[_FLASH] = A.register(conn, tenant_id, name, username, password,
                                                          open_registration=register_open)
                    st.session_state[_VIEW] = "login"
                    st.rerun()
                except CaseError as e:
                    st.error(str(e))
    st.button("返回入口", on_click=_go, args=("home",))


def admin_gate(conn, admin_hash: Optional[str], *, session_key: str = "admin") -> bool:
    """系統管理者驗證。已驗證回傳 True，否則顯示驗證欄位。"""
    if st.session_state.get(session_key):
        return True
    if not admin_hash:
        st.info("尚未設定管理者密碼（CASEMGR_ADMIN_PASSWORD_HASH）。"
                "請在主機上用指令操作，例如 python scripts/accounts.py list。")
        return False
    with st.form(f"admin_login_{session_key}", border=False):
        password = st.text_input("管理者密碼", type="password")
        submitted = st.form_submit_button("驗證管理者", type="primary", use_container_width=True)
    if submitted:
        try:
            if A.verify_admin(conn, password, admin_hash):
                st.session_state[session_key] = True
                st.rerun()
            st.error("管理者密碼不正確")
        except CaseError as e:
            st.error(str(e))
    return False


def render_admin(conn, admin_hash: Optional[str]) -> None:
    """管理入口使用獨立的驗證狀態。"""
    st.markdown(_ENTRY_STYLE, unsafe_allow_html=True)
    with st.container(key="auth_entry"):
        if st.session_state.get(_ADMIN_SESSION):
            with st.container(key="auth_console"):
                title, actions = st.columns([4, 1], vertical_alignment="center")
                title.title("員工帳號管理")
                if actions.button("登出管理者", width="stretch"):
                    st.session_state.pop(_ADMIN_SESSION, None)
                    st.rerun()
                _account_list(conn)
        else:
            with st.container(key="auth_panel"):
                st.caption("千早數位集團")
                st.title("管理者登入")
                admin_gate(conn, admin_hash, session_key=_ADMIN_SESSION)


def _account_list(conn) -> None:
    pending = A.list_accounts(conn, A.PENDING)
    active = A.list_accounts(conn, A.ACTIVE)
    requests, accounts, companies = st.tabs([f"待開通（{len(pending)}）", f"已開通（{len(active)}）", "公司管理"])
    with requests:
        if pending:
            st.info("開通前請向員工本人確認申請。開通後即取得名單上的職務權限。")
        else:
            st.info("目前沒有待開通的申請。")
        for a in pending:
            with st.container(border=True):
                st.text(f"{a['name']}（{a['role']}）｜{a['tenant_name']}")
                st.caption(f"帳號：{a['username']}　申請時間（UTC）：{a['requested_at']}")
                approve, reject = st.columns(2)
                key = f"{a['staff_id']}_{a['username']}"
                if approve.button("開通", type="primary", key=f"ok_{key}"):
                    _act(lambda: A.approve_account(conn, a["staff_id"], a["username"]))
                if reject.button("拒絕", key=f"no_{key}"):
                    _act(lambda: A.remove_account(conn, a["staff_id"]))
    with accounts:
        if not active:
            st.info("目前沒有已開通的帳號。")
        for a in active:
            with st.container(border=True):
                details, action = st.columns([4, 1], vertical_alignment="center")
                details.text(f"{a['name']}（{a['role']}）｜{a['tenant_name']}")
                note = "" if a["active"] else "　已離職，不能登入"
                details.caption(f"帳號：{a['username']}{note}")
                if action.button("停用", key=f"rm_{a['staff_id']}_{a['username']}"):
                    _act(lambda: A.remove_account(conn, a["staff_id"]))
    with companies:
        _company_admin(conn)


def _config_dir():
    import os
    from pathlib import Path

    from .config import CONFIG_DIR
    return Path(os.environ["CASEMGR_CONFIG"]) if os.environ.get("CASEMGR_CONFIG") else CONFIG_DIR


def _apply_new_tenants(conn, entries, industries) -> None:
    """寫入試用客戶設定、同步資料庫並記錄。"""
    from . import cases as C
    from . import tenant_admin as T
    from .config import load_config
    cfg_dir = _config_dir()
    added, path = T.add_tenants(entries, industries, cfg_dir)
    C.seed_tenants(conn, load_config(cfg_dir))
    for t in added:
        tid = conn.execute("SELECT id FROM tenants WHERE code=?", (t["code"],)).fetchone()["id"]
        C.log_event(conn, tid, None, "新增試用公司", "系統管理者", code=t["code"], name=t["name"],
                    industry=t["industry"], file=str(path))
    conn.commit()
    st.session_state[_FLASH] = ("已新增：" + "、".join(f"{t['name']}（{t['code']}）" for t in added) +
                                "。已寫入「試用客戶設定.xlsx」（舊版備份在 config/history/），員工現在可以申請帳號。")
    st.rerun()


def _company_admin(conn) -> None:
    """新增試用公司：畫面輸入一家，或上傳 Excel 一次匯入多家。"""
    import pandas as pd

    from . import tenant_admin as T
    from .config import load_config

    flash = st.session_state.pop(_FLASH, None)
    if flash:
        st.success(flash)
    cfg_dir = _config_dir()
    try:
        cfg = load_config(cfg_dir)
    except Exception as e:  # noqa: BLE001 - 設定檔壞掉時仍顯示管理畫面
        st.error(f"讀不到設定檔：{e}")
        return
    industries = {name: ind.source_file for name, ind in cfg.industries.items()}

    st.subheader("目前的試用公司")
    counts = {r["code"]: r["n"] for r in conn.execute(
        "SELECT t.code, COUNT(c.id) AS n FROM tenants t LEFT JOIN cases c ON c.tenant_id=t.id GROUP BY t.code")}
    st.dataframe(pd.DataFrame([{"客戶代碼": t["code"], "公司名稱": t["name"], "產業": t["industry"],
                                "信箱網域": t["email_domain"], "人員數": len(t["staff"]),
                                "案件數": counts.get(t["code"], 0)} for t in cfg.tenants]),
                 hide_index=True, width="stretch")
    if not industries:
        st.warning("還沒有任何產業設定檔，請先到員工工作區「設定管理」上傳產業設定檔。")
        return
    st.caption("新增的公司會寫進「試用客戶設定.xlsx」，舊版自動備份。新產業請先上傳該產業的設定檔。"
               "要讓主管週報同步到 Google 試算表，還要把客戶代碼加進 GitHub 變數 SHEETS_TENANT_CODE"
               "（公司有案件後再加，否則同步驗證會失敗）。")

    manual, upload, edit = st.tabs(["逐筆輸入", "上傳 Excel 匯入", "修改／停用"])
    with manual:
        with st.form("add_tenant", border=False):
            c1, c2 = st.columns(2)
            code = c1.text_input("客戶代碼", max_chars=8, help="英文大寫開頭，2 到 8 個英文大寫或數字，例如 XY")
            name = c2.text_input("公司名稱")
            c3, c4 = st.columns(2)
            industry = c3.selectbox("產業", list(industries))
            domain = c4.text_input("信箱網域（選填）", placeholder="example.com.tw",
                                   help="用來辨認客戶來信屬於哪家公司")
            st.markdown("**人員名單**（至少一位業務主管）")
            staff = st.data_editor(
                pd.DataFrame([{"姓名": "", "職務": "業務主管", "信箱": ""},
                              {"姓名": "", "職務": "業務", "信箱": ""}]),
                num_rows="dynamic", hide_index=True, width="stretch", key="new_staff",
                column_config={"職務": st.column_config.SelectboxColumn("職務", options=list(T.ROLES), required=True)})
            submitted = st.form_submit_button("新增公司", type="primary")
        if submitted:
            people = [{"name": r.get("姓名"), "role": r.get("職務"), "email": r.get("信箱")}
                      for r in staff.fillna("").to_dict("records")]
            try:
                _apply_new_tenants(conn, [({"code": code, "name": name, "industry": industry,
                                            "email_domain": domain}, people)], industries)
            except ValueError as e:
                st.error(f"沒有新增：{e}")

    with upload:
        st.write("用範本填好公司與人員後上傳，可一次新增多家。任何一家有錯就全部不寫入。")
        st.download_button("下載匯入範本", T.import_template(), "新增公司匯入範本.xlsx",
                           "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        up = st.file_uploader("上傳匯入檔（.xlsx）", type=["xlsx"], key="tenant_import")
        if up is not None:
            try:
                entries = T.read_import(up.getvalue())
            except ValueError as e:
                st.error(str(e))
            else:
                st.dataframe(pd.DataFrame([{"客戶代碼": t["code"], "公司名稱": t["name"], "產業": t["industry"],
                                            "信箱網域": t["email_domain"],
                                            "人員": "、".join(f"{p['name']}（{p['role']}）" for p in s)}
                                           for t, s in entries]), hide_index=True, width="stretch")
                if st.button(f"確認匯入 {len(entries)} 家公司", type="primary"):
                    try:
                        _apply_new_tenants(conn, entries, industries)
                    except ValueError as e:
                        st.error(f"沒有匯入：{e}")

    with edit:
        _edit_tenant(conn, cfg, industries, counts)


def _edit_tenant(conn, cfg, industries, counts) -> None:
    """修改公司資料與人員名單，或停用（從試用名單移除，資料保留）。"""
    import pandas as pd

    from . import cases as C
    from . import tenant_admin as T
    from .config import load_config

    names = {t["code"]: f"{t['name']}（{t['code']}）" for t in cfg.tenants}
    code = st.selectbox("選擇公司", list(names), format_func=names.__getitem__, key="edit_tenant_code")
    t = next(x for x in cfg.tenants if x["code"] == code)
    n_cases = counts.get(code, 0)
    cfg_dir = _config_dir()

    def done(message, **detail):
        C.seed_tenants(conn, load_config(cfg_dir))
        tid = conn.execute("SELECT id FROM tenants WHERE code=?", (code,)).fetchone()["id"]
        C.log_event(conn, tid, None, message, "系統管理者", code=code, **detail)
        conn.commit()
        st.session_state[_FLASH] = f"{t['name']}（{code}）已{message[:2]}。設定檔舊版備份在 config/history/。"
        st.rerun()

    with st.form(f"edit_tenant_{code}", border=False):
        c1, c2 = st.columns(2)
        name = c1.text_input("公司名稱", value=t["name"])
        options = list(industries)
        industry = c2.selectbox("產業", options, index=options.index(t["industry"]) if t["industry"] in options else 0,
                                disabled=bool(n_cases),
                                help=f"已有 {n_cases} 件案件，不能更換產業" if n_cases else None)
        domain = st.text_input("信箱網域（選填）", value=t["email_domain"])
        st.markdown("**人員名單**")
        st.caption("刪掉的人會改為離職，不能再登入或核准；改名等於刪掉舊名、新增新名（舊帳號會失效）。")
        staff = st.data_editor(
            pd.DataFrame([{"姓名": p["name"], "職務": p["role"], "信箱": p["email"] or ""} for p in t["staff"]]
                         or [{"姓名": "", "職務": "業務主管", "信箱": ""}]),
            num_rows="dynamic", hide_index=True, width="stretch", key=f"edit_staff_{code}",
            column_config={"職務": st.column_config.SelectboxColumn("職務", options=list(T.ROLES), required=True)})
        saved = st.form_submit_button("儲存修改", type="primary")
    if saved:
        people = [{"name": r.get("姓名"), "role": r.get("職務"), "email": r.get("信箱")}
                  for r in staff.fillna("").to_dict("records")]
        try:
            T.update_tenant(code, {"name": name, "industry": t["industry"] if n_cases else industry,
                                   "email_domain": domain}, people, industries, cfg_dir, n_cases)
            done("修改試用公司", name=name)
        except ValueError as e:
            st.error(f"沒有儲存：{e}")

    with st.expander("停用這家公司"):
        st.warning(f"停用後 {t['name']} 會從試用名單移除，員工無法登入。資料庫裡的 {n_cases} 件案件與紀錄都會保留；"
                   "之後用相同客戶代碼重新新增即可恢復。若代碼在 GitHub 變數 SHEETS_TENANT_CODE 裡，請一併移除，"
                   "否則週報同步會失敗。")
        sure = st.checkbox(f"我確定要停用 {t['name']}（{code}）", key=f"sure_{code}")
        if st.button("停用", disabled=not sure, key=f"remove_{code}"):
            try:
                T.remove_tenant(code, industries, cfg_dir)
                done("停用試用公司", cases_kept=n_cases)
            except ValueError as e:
                st.error(f"沒有停用：{e}")


def _act(action) -> None:
    try:
        action()
    except CaseError as e:
        st.error(str(e))
    else:
        st.rerun()
