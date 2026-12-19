import re
import time
import asyncio
import datetime
from typing import Optional
from urllib.parse import urlparse
import requests
from fastapi import APIRouter, Request, Form, BackgroundTasks
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse, Response

import database
import core
from mikrotik import live_pool

router = APIRouter()


@router.get("/api/live-speed/{username}")
def api_live_speed(username: str):
    try:
        driver = database.get_setting("router_driver", "mikrotik_api")
        host = database.get_setting("mikrotik_host", "")
        port = int(database.get_setting("mikrotik_port", "8728") or 8728)
        user = database.get_setting("mikrotik_user", "admin")
        pwd = database.get_setting("mikrotik_pass", "")
        return live_pool.get_live_speed(driver, host, port, user, pwd, username)
    except Exception as e:
        return {"rx_mbps": 0.0, "tx_mbps": 0.0, "dl_bps": 0, "ul_bps": 0, "online": False, "error": str(e)}


@router.get("/admin", response_class=HTMLResponse)
def admin_dashboard(request: Request, background_tasks: BackgroundTasks, edit_id: Optional[int] = None, msg: Optional[str] = None):
    if not core.is_authenticated(request):
        return RedirectResponse(url="/login")

    company = core.h(core.get_company_name())
    newly_expired = database.sync_expired_customers()
    customers = database.get_all_customers()
    stats = database.get_stats()
    edit_cust = database.get_customer_by_id(edit_id) if edit_id else None

    actives, secrets_list, mk_online = {}, [], False
    profiles = core.PROFILES_CACHE["data"]
    router_now = None
    try:
        core.restore_olt_forward(force=False)
    except Exception:
        pass
    try:
        api = core.get_mikrotik_conn()
        actives = api.get_active_pppoe()
        secrets_list = api.get_all_secrets()
        if time.time() - core.PROFILES_CACHE["ts"] > 300:
            core.PROFILES_CACHE["data"] = api.get_profiles() or profiles
            core.PROFILES_CACHE["ts"] = time.time()
            profiles = core.PROFILES_CACHE["data"]
        router_now = core.parse_mk_dt(api.get_router_clock())
        api.close()
        mk_online = True
    except Exception:
        pass

    secret_by_uname = {(s.get("name") or "").strip().lower(): s for s in secrets_list}
    actives_by_lower = {k.strip().lower(): v for k, v in actives.items()}
    block_mode = core.get_block_mode()

    if mk_online:
        skip_disable = {
            (s.get("name") or "").strip().lower()
            for s in secrets_list
            if s.get("disabled") and core.was_recently_unblocked(s.get("name") or "")
        }
        mk_added, mk_disabled_synced = database.sync_mikrotik_all(secrets_list, skip_disable_lower=skip_disable)
        if mk_added or mk_disabled_synced:
            customers = database.get_all_customers()
            stats = database.get_stats()

        expired_names_lower = {u.strip().lower() for u in database.get_all_expired_usernames()}
        to_block = [(u, actives[u]["address"]) for u in actives if u.strip().lower() in expired_names_lower]
        active_lower = {u.strip().lower() for u in actives}
        queued_lower = {u.strip().lower() for u, _ in to_block}
        for u in newly_expired:
            ul = u.strip().lower()
            if ul not in active_lower and ul not in queued_lower:
                to_block.append((u, None))
                queued_lower.add(ul)
        if block_mode in ("disable_secret", "both"):
            for ul in expired_names_lower:
                sec = secret_by_uname.get(ul)
                if sec and not sec.get("disabled") and ul not in queued_lower:
                    to_block.append((sec["name"], None))
                    queued_lower.add(ul)
        if to_block:
            background_tasks.add_task(core.enforce_expired_active_users, to_block)

    cust_rows_html = ""
    for c in customers:
        uname = c["username"]
        uname_l = uname.strip().lower()
        sec = secret_by_uname.get(uname_l, {})
        is_online = uname_l in actives_by_lower
        act = actives_by_lower.get(uname_l, {})
        ip, uptime = act.get("address", "Offline"), act.get("uptime", "Offline")
        mac = act.get("caller_id") or c.get("mac_address") or sec.get("last_caller_id") or "No MAC"
        usage_gb = act.get("usage_gb", 0.0) if is_online else 0.0

        r_port = int(c.get("router_port") or 8080)
        r_scheme = (c.get("router_scheme") or "http").strip().lower()
        r_pass = c.get("router_pass") or ""
        if is_online:
            online_badge = f'<span class="badge bg-success-subtle text-success border border-success-subtle rounded-pill px-2">● Online</span> <span class="text-secondary small fw-bold">{core.h(uptime)}</span> <button type="button" class="btn btn-link btn-sm p-0 ms-1 text-decoration-none badge bg-info-subtle text-primary border border-info-subtle" data-username="{core.h(uname)}" data-name="{core.h(c["name"] or uname)}" onclick="openLiveSpeedBtn(this)"><i class="fa-solid fa-chart-line"></i> Live</button> <a href="/admin/router-access/open/{c["id"]}" target="_blank" class="btn btn-link btn-sm p-0 ms-1 text-decoration-none badge bg-dark-subtle text-dark border border-secondary-subtle"><i class="fa-solid fa-globe me-1"></i>Router</a>'
        else:
            ago = core.format_offline_ago(router_now, sec.get("last_logged_out", ""))
            ago_html = f' <span class="text-danger small fw-bold">• {core.h(ago)}</span>' if ago else ""
            online_badge = f'<span class="badge bg-secondary-subtle text-secondary border border-secondary-subtle rounded-pill px-2">○ Offline</span>{ago_html}'

        time_lbl, time_cls, st_lbl, st_cls = core.calculate_expiry_label(c["expiry_date"], c["status"])
        dname = core.h(c["name"] or uname)
        try:
            exp_fmt = datetime.datetime.strptime(c["expiry_date"][:19], "%Y-%m-%d %H:%M:%S").strftime("%b %d %Y %H:%M")
        except Exception:
            exp_fmt = core.h(c["expiry_date"])

        bind_badge = '<span class="badge bg-primary-subtle text-primary border border-primary-subtle"><i class="fa-solid fa-lock"></i> Bound</span>' if c.get("mac_address") else '<span class="badge bg-light text-muted border"><i class="fa-solid fa-lock-open"></i> Unbound</span>'
        olt_pon, olt_onuid, onu_sn = int(c.get("olt_pon") or 0), int(c.get("olt_onuid") or 0), (c.get("onu_sn") or "")
        onu_badge = f'<button type="button" class="badge bg-dark text-white border-0 mt-1" onclick="openOpticalModal({olt_pon}, {olt_onuid}, \'{core.h(onu_sn)}\')"><i class="fa-solid fa-signal text-info me-1"></i>PON{olt_pon}:{olt_onuid} ({core.h(onu_sn)})</button>' if olt_pon and olt_onuid else ""
        phone_html = core.h(c["phone"]) if c["phone"] else '<span class="text-muted">No Mobile</span>'
        search_txt = core.h((uname + " " + (c["name"] or "") + " " + (c["phone"] or "") + " " + onu_sn + " " + mac).lower())
        net_btn = f'<a href="/admin/toggle-suspend/{c["id"]}" data-cid="{c["id"]}" data-act="toggle" onclick="return ajaxLink(event,this)" class="btn btn-sm btn-outline-danger fw-bold net-toggle-btn" title="নেট বন্ধ করুন"><i class="fa-solid fa-power-off"></i> Off</a>' if c["status"] == "active" else f'<a href="/admin/toggle-suspend/{c["id"]}" data-cid="{c["id"]}" data-act="toggle" onclick="return ajaxLink(event,this)" class="btn btn-sm btn-success fw-bold net-toggle-btn" title="নেট চালু করুন"><i class="fa-solid fa-power-off"></i> On</a>'
        online_st = "online" if is_online else "offline"
        cust_rows_html += f"""
        <div id="cust-card-{c['id']}" class="card mb-2 p-2 border customer-card" data-search="{search_txt}" data-status="{core.h(c['status'])}" data-online="{online_st}">
            <div class="row align-items-center g-2">
                <div class="col-12 col-md-3">
                    <div class="d-flex align-items-center flex-wrap gap-1 mb-1 online-wrap">{online_badge}</div>
                    <div class="small text-secondary mb-1"><i class="fa-solid fa-arrow-down-up-across-line text-primary"></i> <b>{usage_gb:.2f} GB</b> &nbsp; <i class="fa-solid fa-network-wired text-muted"></i> <b>{core.h(ip)}</b></div>
                    <div class="small text-muted"><i class="fa-solid fa-fingerprint"></i> <span class="text-secondary">{core.h(mac)}</span> <span class="bind-wrap">{bind_badge}</span></div>
                    {onu_badge}
                </div>
                <div class="col-12 col-md-3">
                    <div class="text-primary fw-bold small">#{c['id'] + 40500}</div>
                    <div class="text-primary small mb-1"><i class="fa-solid fa-phone"></i> {phone_html}</div>
                    <div class="fw-bold fs-6 text-dark">{dname}</div>
                    <div class="small text-muted"><i class="fa-solid fa-user text-primary"></i> {core.h(uname)} &nbsp; <i class="fa-solid fa-key text-muted"></i> {core.h(c['password'])}</div>
                </div>
                <div class="col-6 col-md-2">
                    <div class="small text-secondary"><i class="fa-solid fa-server"></i> {core.h(c['profile'])}</div>
                    <div class="small text-secondary mt-1"><i class="fa-solid fa-cubes"></i> {core.h(c['package_name'])}</div>
                </div>
                <div class="col-6 col-md-3">
                    <div class="d-flex align-items-center flex-wrap gap-1 mb-1 status-wrap"><span class="badge {st_cls} rounded-pill">{st_lbl}</span><span class="badge {time_cls} rounded-pill">⌛ {time_lbl}</span></div>
                    <div class="small text-dark fw-bold mb-1"><i class="fa-solid fa-bangladeshi-taka-sign text-primary"></i> {c['package_price']} TK</div>
                    <div class="small text-secondary exp-text"><i class="fa-regular fa-calendar-days text-danger"></i> {exp_fmt}</div>
                </div>
                <div class="col-auto ms-auto d-flex align-items-center gap-2">
                    {net_btn}
                    <button type="button" class="btn btn-outline-primary rounded-circle p-0 d-flex align-items-center justify-content-center" style="width:42px;height:42px;"
                        data-id="{c['id']}" data-name="{dname}" data-username="{core.h(uname)}" data-status="{core.h(c['status'])}"
                        data-ip="{core.h(ip if is_online else '')}" data-rport="{r_port}" data-rscheme="{core.h(r_scheme)}" data-rpass="{core.h(r_pass)}"
                        data-mac="{core.h(act.get('caller_id', '') if is_online else '')}" data-bound="{core.h(c.get('mac_address') or '')}"
                        data-pon="{olt_pon}" data-onuid="{olt_onuid}" data-sn="{core.h(onu_sn)}" onclick="openActionDrawer(this)">
                        <i class="fa-solid fa-sliders fs-5"></i>
                    </button>
                </div>
            </div>
        </div>"""

    def profile_options(selected):
        opts = list(profiles) + ([selected] if selected and selected not in profiles else [])
        res_opts = ""
        for p in opts:
            sel = "selected" if p == selected else ""
            res_opts += f'<option value="{core.h(p)}" {sel}>{core.h(p)}</option>'
        return res_opts

    edit_form_html = ""
    if edit_cust:
        sel_act = "selected" if edit_cust["status"] == "active" else ""
        sel_exp = "selected" if edit_cust["status"] == "expired" else ""
        edit_form_html = f"""
        <div class="card shadow border-primary mb-4"><div class="card-header bg-primary text-white fw-bold d-flex justify-content-between align-items-center"><span>গ্রাহক এডিট করুন: {core.h(edit_cust['username'])}</span><a href="/admin" class="btn btn-sm btn-light">বাতিল</a></div>
        <div class="card-body"><form method="POST" action="/admin/update-customer"><input type="hidden" name="cust_id" value="{edit_cust['id']}"><div class="row g-3">
            <div class="col-md-2"><label class="form-label fw-bold">PPPoE আইডি</label><input type="text" class="form-control" value="{core.h(edit_cust['username'])}" disabled></div>
            <div class="col-md-3"><label class="form-label fw-bold">গ্রাহকের নাম</label><input type="text" name="name" class="form-control" value="{core.h(edit_cust['name'])}"></div>
            <div class="col-md-2"><label class="form-label fw-bold">মোবাইল</label><input type="text" name="phone" class="form-control" value="{core.h(edit_cust['phone'])}"></div>
            <div class="col-md-2"><label class="form-label fw-bold">PPPoE পাসওয়ার্ড</label><input type="text" name="password" class="form-control" value="{core.h(edit_cust['password'])}"></div>
            <div class="col-md-3"><label class="form-label fw-bold">MikroTik প্রোফাইল</label><select name="profile" class="form-select">{profile_options(edit_cust['profile'])}</select></div>
            <div class="col-md-2"><label class="form-label fw-bold">প্যাকেজের নাম</label><input type="text" name="package_name" class="form-control" value="{core.h(edit_cust['package_name'])}"></div>
            <div class="col-md-2"><label class="form-label fw-bold">মাসিক বিল (৳)</label><input type="number" name="package_price" class="form-control" value="{edit_cust['package_price']}"></div>
            <div class="col-md-3"><label class="form-label fw-bold">মেয়াদ</label><input type="text" name="expiry_date" class="form-control" value="{core.h(edit_cust['expiry_date'])}"></div>
            <div class="col-md-2"><label class="form-label fw-bold">স্ট্যাটাস</label><select name="status" class="form-select"><option value="active" {sel_act}>Active</option><option value="expired" {sel_exp}>Expired</option></select></div>
        </div><div class="mt-3"><button type="submit" class="btn btn-success fw-bold px-4">আপডেট করুন</button> <a href="/admin" class="btn btn-secondary">বাতিল</a></div></form></div></div>"""

    msg_alert = f'<div class="alert alert-info alert-dismissible fade show">{core.h(msg)}<button type="button" class="btn-close" data-bs-dismiss="alert"></button></div>' if msg else ""
    ra_state = core.get_router_access_state()
    ra_banner = ""
    if ra_state:
        rem_min = max(1, int((float(ra_state.get("expires_at", 0)) - time.time() + 59) // 60))
        ra_banner = f'<div id="routerActiveBanner" class="alert alert-warning d-flex flex-wrap justify-content-between align-items-center gap-2 py-2"><div><i class="fa-solid fa-route me-1"></i> কাস্টমার রাউটার <b>{core.h(ra_state.get("username"))}</b> ({core.h(ra_state.get("ip"))}:{ra_state.get("port")}) এখন পোর্ট ফরওয়ার্ডে চালু আছে (~{rem_min} মিনিট বাকি)।</div><div class="d-flex gap-2"><a href="/rproxy/" target="_blank" class="btn btn-sm btn-primary fw-bold">রাউটার খুলুন</a><button type="button" class="btn btn-sm btn-dark fw-bold" onclick="restoreOltAccess()">OLT-তে ফিরে যান</button></div></div>'

    return f"""<!DOCTYPE html><html lang="bn"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{company} - Admin Dashboard</title>
<link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.4.0/css/all.min.css">
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.3/dist/chart.umd.min.js"></script>
<style>body{{background:#eef2f6;font-family:'Segoe UI',sans-serif;}}.card{{border-radius:12px;}}.stat-card{{border-radius:12px;padding:18px;color:white;}}.action-btn{{border-radius:10px;padding:10px 12px;font-weight:600;display:inline-flex;align-items:center;justify-content:center;gap:6px;font-size:14px;text-decoration:none;}}</style>
</head><body class="p-2 p-md-4"><div class="container-fluid">
    {core.admin_navbar("dashboard")} {msg_alert} {ra_banner}
    <div class="d-flex justify-content-end mb-3">
        <button class="btn btn-success fw-bold btn-sm" data-bs-toggle="modal" data-bs-target="#newCustomerModal"><i class="fa-solid fa-user-plus me-1"></i> নতুন গ্রাহক</button>
    </div>
    <div class="row g-3 mb-4">
        <div class="col-6 col-md-3"><div class="stat-card bg-primary shadow-sm" style="cursor:pointer;" onclick="setCardFilter('all')"><small class="fw-bold opacity-75">মোট গ্রাহক</small><h2 class="fw-bold mb-0" id="stat-total">{stats['total']}</h2></div></div>
        <div class="col-6 col-md-3"><div class="stat-card bg-success shadow-sm" style="cursor:pointer;" onclick="setCardFilter('active')"><small class="fw-bold opacity-75">সচল গ্রাহক</small><h2 class="fw-bold mb-0" id="stat-active">{stats['active']}</h2></div></div>
        <div class="col-6 col-md-3"><div class="stat-card bg-danger shadow-sm" style="cursor:pointer;" onclick="setCardFilter('expired')"><small class="fw-bold opacity-75">মেয়াদোত্তীর্ণ</small><h2 class="fw-bold mb-0" id="stat-expired">{stats['expired']}</h2></div></div>
        <div class="col-6 col-md-3"><a href="/admin/payments" class="text-decoration-none"><div class="stat-card bg-dark shadow-sm"><small class="fw-bold opacity-75">মোট কালেকশন (দেখুন ➔)</small><h2 class="fw-bold mb-0">{stats['total_revenue']} ৳</h2></div></a></div>
    </div>
    {edit_form_html}
    <div class="card p-3 mb-3 bg-white border-0 shadow-sm"><div class="row align-items-center g-2">
        <div class="col-md-5"><input type="text" id="custSearchInput" class="form-control" placeholder="গ্রাহকের নাম, ইউজার আইডি, মোবাইল, MAC বা ONU SN দিয়ে খুঁজুন..." onkeyup="filterCustomerCards()"></div>
        <div class="col-md-7 text-md-end d-flex flex-wrap justify-content-md-end gap-1">
            <button type="button" class="btn btn-sm btn-outline-primary fw-bold filter-pill active" data-filter="all" onclick="setCardFilter('all')">সব (<span id="cnt-all">{len(customers)}</span>)</button>
            <button type="button" class="btn btn-sm btn-outline-success fw-bold filter-pill" data-filter="online" onclick="setCardFilter('online')">অনলাইন (<span id="cnt-online">{sum(1 for c in customers if c['username'].strip().lower() in actives_by_lower)}</span>)</button>
            <button type="button" class="btn btn-sm btn-outline-secondary fw-bold filter-pill" data-filter="offline" onclick="setCardFilter('offline')">অফলাইন (<span id="cnt-offline">{sum(1 for c in customers if c['username'].strip().lower() not in actives_by_lower)}</span>)</button>
            <button type="button" class="btn btn-sm btn-outline-primary fw-bold filter-pill" data-filter="active" onclick="setCardFilter('active')">Active (<span id="cnt-active">{stats['active']}</span>)</button>
            <button type="button" class="btn btn-sm btn-outline-danger fw-bold filter-pill" data-filter="expired" onclick="setCardFilter('expired')">Expired (<span id="cnt-expired">{stats['expired']}</span>)</button>
        </div>
    </div></div>
    <div id="customerCardsContainer">{cust_rows_html or '<div class="alert alert-light text-center">কোনো গ্রাহক নেই।</div>'}</div>
</div>

<div class="modal fade" id="actionModal" tabindex="-1"><div class="modal-dialog modal-dialog-centered"><div class="modal-content border-0 shadow"><div class="modal-header border-bottom"><h5 class="modal-title fw-bold" id="actionModalTitle">Actions</h5><button type="button" class="btn-close" data-bs-dismiss="modal"></button></div><div class="modal-body p-4"><div class="row g-2" id="actionButtonsGrid"></div></div></div></div></div>

<div class="modal fade" id="speedModal" tabindex="-1"><div class="modal-dialog modal-dialog-centered"><div class="modal-content border-0 shadow" style="border-radius:16px;">
    <div class="modal-header border-0 pb-1"><h6 class="modal-title fw-bold text-secondary" id="speedUserLabel">Live Traffic Monitor</h6><span class="badge bg-success ms-2" id="speedOnlineStatus">● Live</span></div>
    <div class="modal-body pt-2 pb-3 px-4">
        <div class="mb-2" style="font-size:15px;"><b style="color:#16a34a;">Download:</b> <span id="dlText" class="fw-bold text-dark">0 bps</span></div>
        <hr class="my-2 opacity-25">
        <div class="mb-3" style="font-size:15px;"><b style="color:#dc2626;">Upload:</b> <span id="ulText" class="fw-bold text-dark">0 bps</span></div>
        <div class="d-flex justify-content-end gap-3 small mb-2 text-secondary">
            <span><span style="display:inline-block;width:10px;height:10px;border-radius:50%;background:#ef4444;"></span> Upload</span>
            <span><span style="display:inline-block;width:10px;height:10px;border-radius:50%;background:#22c55e;"></span> Download</span>
        </div>
        <div style="height:220px;"><canvas id="speedChart"></canvas></div>
        <div class="text-end mt-3"><button type="button" class="btn px-4 fw-bold text-white" style="background:#5b6b7f;border-radius:10px;" data-bs-dismiss="modal">Close</button></div>
    </div>
</div></div></div>

<div class="modal fade" id="opticalModal" tabindex="-1"><div class="modal-dialog modal-dialog-centered"><div class="modal-content border-0 shadow"><div class="modal-header bg-dark text-white"><h5 class="modal-title fw-bold"><i class="fa-solid fa-signal text-info me-2"></i>ONU Optical Signal</h5><button type="button" class="btn-close btn-close-white" data-bs-dismiss="modal"></button></div><div class="modal-body" id="opticalModalBody">লোড হচ্ছে...</div></div></div></div>
<div class="modal fade" id="routerLoginModal" tabindex="-1"><div class="modal-dialog modal-dialog-centered"><div class="modal-content border-0 shadow"><div class="modal-header bg-dark text-white"><h5 class="modal-title fw-bold"><i class="fa-solid fa-globe text-info me-2"></i>কাস্টমার রাউটার লগইন</h5><button type="button" class="btn-close btn-close-white" data-bs-dismiss="modal"></button></div><div class="modal-body">
    <input type="hidden" id="rlCustId">
    <div class="alert alert-light border py-2 mb-3 small"><b id="rlCustName"></b> (<span id="rlCustUser"></span>) • IP: <b id="rlCustIp" class="text-primary"></b></div>
    <div class="row g-2 mb-2">
        <div class="col-6"><label class="form-label small fw-bold">Router Remote Port</label><input type="number" id="rlPort" class="form-control" value="8080" min="1" max="65535"></div>
        <div class="col-6"><label class="form-label small fw-bold">Protocol</label><select id="rlScheme" class="form-select"><option value="http">HTTP (http://)</option><option value="https">HTTPS (https://)</option></select></div>
    </div>
    <div class="d-flex gap-1 mb-3"><span class="small text-muted me-1">দ্রুত পোর্ট:</span><button type="button" class="btn btn-xs btn-outline-secondary py-0 px-2" onclick="setRlPort(8080,'http')">8080</button><button type="button" class="btn btn-xs btn-outline-secondary py-0 px-2" onclick="setRlPort(80,'http')">80</button><button type="button" class="btn btn-xs btn-outline-secondary py-0 px-2" onclick="setRlPort(443,'https')">443</button></div>
    <div class="mb-3"><label class="form-label small fw-bold">রাউটার পাসওয়ার্ড (সংরক্ষণের জন্য)</label><div class="input-group"><input type="text" id="rlPass" class="form-control" placeholder="রাউটারের লগইন পাসওয়ার্ড"><button type="button" class="btn btn-outline-secondary" onclick="copyRlPass()" title="কপি"><i class="fa-regular fa-copy"></i></button></div></div>
    <div id="rlResult" class="mb-2"></div>
    <div class="d-grid gap-2"><button type="button" id="rlConnectBtn" class="btn btn-primary fw-bold" onclick="connectCustomerRouter()"><i class="fa-solid fa-up-right-from-square me-1"></i> কানেক্ট ও রাউটার খুলুন</button><button type="button" class="btn btn-outline-dark btn-sm fw-bold" onclick="restoreOltAccess()"><i class="fa-solid fa-rotate-left me-1"></i> OLT-তে ফিরে যান</button></div>
    <div class="small text-muted mt-2">বিঃদ্রঃ কাস্টমারের রাউটারে Remote Management (port 8080/80) অন থাকতে হবে। কাজ শেষে OLT-তে ফিরে আসুন (অথবা ১০ মিনিট পর অটো ফিরে আসবে)।</div>
</div></div></div></div>
<div class="modal fade" id="newCustomerModal" tabindex="-1"><div class="modal-dialog modal-lg"><div class="modal-content"><div class="modal-header bg-primary text-white"><h5 class="modal-title fw-bold">নতুন গ্রাহক যুক্ত করুন</h5><button type="button" class="btn-close btn-close-white" data-bs-dismiss="modal"></button></div><form method="POST" action="/admin/create-customer"><div class="modal-body"><div class="row g-3"><div class="col-md-6"><label class="form-label fw-bold">PPPoE ইউজার আইডি *</label><input type="text" name="username" class="form-control" required></div><div class="col-md-6"><label class="form-label fw-bold">PPPoE পাসওয়ার্ড *</label><input type="text" name="password" class="form-control" value="123456" required></div><div class="col-md-6"><label class="form-label fw-bold">গ্রাহকের নাম</label><input type="text" name="name" class="form-control"></div><div class="col-md-6"><label class="form-label fw-bold">মোবাইল নম্বর</label><input type="text" name="phone" class="form-control"></div><div class="col-md-4"><label class="form-label fw-bold">প্যাকেজ নাম</label><input type="text" name="package_name" class="form-control" value="25 Mbps"></div><div class="col-md-4"><label class="form-label fw-bold">মাসিক বিল (৳)</label><input type="number" name="package_price" class="form-control" value="525"></div><div class="col-md-4"><label class="form-label fw-bold">প্রোফাইল</label><select name="profile" class="form-select">{profile_options('default')}</select></div><div class="col-md-6"><label class="form-label fw-bold">প্রাথমিক মেয়াদ (দিন)</label><input type="number" name="days_valid" class="form-control" value="30"></div></div></div><div class="modal-footer"><button type="button" class="btn btn-secondary" data-bs-dismiss="modal">বন্ধ</button><button type="submit" class="btn btn-primary fw-bold">সংরক্ষণ করুন</button></div></form></div></div></div>

<script src="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/js/bootstrap.bundle.min.js"></script>
<script>
let curCardFilter="all";
function setCardFilter(f){{
    curCardFilter=f;
    document.querySelectorAll(".filter-pill").forEach(b=>b.classList.toggle("active",b.dataset.filter===f));
    filterCustomerCards();
}}
function updateFilterCounts(){{
    const cards=document.querySelectorAll(".customer-card");
    let total=cards.length, active=0, expired=0, online=0, offline=0;
    cards.forEach(c=>{{
        if(c.getAttribute("data-status")==="active")active++;
        else if(c.getAttribute("data-status")==="expired")expired++;
        if(c.getAttribute("data-online")==="online")online++;
        else offline++;
    }});
    const setTxt=(id,v)=>{{const e=document.getElementById(id);if(e)e.innerText=v;}};
    setTxt("stat-total",total);setTxt("stat-active",active);setTxt("stat-expired",expired);
    setTxt("cnt-all",total);setTxt("cnt-online",online);setTxt("cnt-offline",offline);
    setTxt("cnt-active",active);setTxt("cnt-expired",expired);
}}
function filterCustomerCards(){{
    const q=document.getElementById("custSearchInput").value.toLowerCase();
    document.querySelectorAll(".customer-card").forEach(c=>{{
        const okQ=c.getAttribute("data-search").includes(q);
        const st=c.getAttribute("data-status"), on=c.getAttribute("data-online");
        const okF=(curCardFilter==="all")||(curCardFilter==="active"&&st==="active")||(curCardFilter==="expired"&&st==="expired")||(curCardFilter==="online"&&on==="online")||(curCardFilter==="offline"&&on==="offline");
        c.style.display=(okQ&&okF)?"":"none";
    }});
}}
let actionModalInstance=null;
function showToast(msg, ok=true){{
    let box=document.getElementById("toastBox");
    if(!box){{box=document.createElement("div");box.id="toastBox";box.className="position-fixed bottom-0 end-0 p-3";box.style.zIndex="2000";document.body.appendChild(box);}}
    const el=document.createElement("div");
    el.className=`alert ${{ok?"alert-success":"alert-danger"}} shadow fw-bold mb-2 py-2 px-3`;
    el.innerText=(ok?"✅ ":"❌ ")+msg;
    box.appendChild(el);
    setTimeout(()=>el.remove(),3000);
}}
async function ajaxLink(e,el){{e.preventDefault();return runAjaxAction(el.href,el.dataset.act,el.dataset.cid);}}
async function runAjaxAction(url,act,cid){{
    try{{
        const res=await fetch(url,{{headers:{{"X-Ajax":"1"}}}});
        const d=await res.json();
        if(!d.ok){{showToast(d.error||"সমস্যা হয়েছে!",false);return false;}}
        showToast(d.msg||"সম্পন্ন হয়েছে!",true);
        if(actionModalInstance)actionModalInstance.hide();
        const card=document.getElementById("cust-card-"+cid);
        if(!card)return false;
        const btn=card.querySelector(".btn-outline-primary.rounded-circle");
        if(act==="delete"){{card.style.opacity="0.3";setTimeout(()=>{{card.remove();updateFilterCounts();filterCustomerCards();}},250);return false;}}
        if(act==="kick"){{
            card.dataset.online="offline";
            card.querySelector(".online-wrap").innerHTML='<span class="badge bg-secondary-subtle text-secondary border border-secondary-subtle rounded-pill px-2">○ Offline</span> <span class="text-danger small fw-bold">• এইমাত্র</span>';
            updateFilterCounts();
            filterCustomerCards();
        }}
        if(act==="bind"){{
            card.querySelector(".bind-wrap").innerHTML=d.bound?'<span class="badge bg-primary-subtle text-primary border border-primary-subtle"><i class="fa-solid fa-lock"></i> Bound</span>':'<span class="badge bg-light text-muted border"><i class="fa-solid fa-lock-open"></i> Unbound</span>';
            if(btn)btn.dataset.bound=d.bound?(d.mac||"1"):"";
        }}
        if(act==="toggle"||act==="extend"){{
            card.dataset.status=d.status;
            if(btn)btn.dataset.status=d.status;
            if(d.status_html)card.querySelector(".status-wrap").innerHTML=d.status_html;
            if(d.expiry)card.querySelector(".exp-text").innerHTML='<i class="fa-regular fa-calendar-days text-danger"></i> '+d.expiry;
            const nb=card.querySelector(".net-toggle-btn");
            if(nb){{
                nb.className=d.status==="active"?"btn btn-sm btn-outline-danger fw-bold net-toggle-btn":"btn btn-sm btn-success fw-bold net-toggle-btn";
                nb.innerHTML=d.status==="active"?'<i class="fa-solid fa-power-off"></i> Off':'<i class="fa-solid fa-power-off"></i> On';
            }}
            updateFilterCounts();
            filterCustomerCards();
        }}
    }}catch(err){{showToast("নেটওয়ার্ক ত্রুটি!",false);}}
    return false;
}}
function openActionDrawer(btn){{
    const d=btn.dataset;
    document.getElementById("actionModalTitle").innerText="Customer: #"+(parseInt(d.id)+40500)+" ("+d.name+")";
    const suspendLabel=d.status==="active"?'<i class="fa-solid fa-circle-pause"></i> Suspend':'<i class="fa-solid fa-circle-play"></i> Activate';
    const macBtn=d.bound?`<button onclick="runAjaxAction('/admin/bind-mac/${{d.id}}?unbind=1','bind',${{d.id}})" class="btn btn-outline-dark w-100 action-btn"><i class="fa-solid fa-lock-open"></i> Unbind MAC</button>`:(d.mac?`<button onclick="runAjaxAction('/admin/bind-mac/${{d.id}}?mac=${{encodeURIComponent(d.mac)}}','bind',${{d.id}})" class="btn btn-outline-dark w-100 action-btn"><i class="fa-solid fa-lock"></i> Bind MAC</button>`:`<button disabled class="btn btn-outline-secondary w-100 action-btn"><i class="fa-solid fa-lock"></i> Offline</button>`);
    const routerBtn=d.ip?`<div class="col-6"><a href="/admin/router-access/open/${{d.id}}" target="_blank" onclick="if(actionModalInstance)actionModalInstance.hide()" class="btn btn-outline-dark w-100 action-btn"><i class="fa-solid fa-globe"></i> Router</a></div>`:'';
    const onuBtn=(parseInt(d.pon)>0&&parseInt(d.onuid)>0)?`<div class="col-6"><button onclick="actionModalInstance.hide();openOpticalModal(${{d.pon}},${{d.onuid}},'${{d.sn}}')" class="btn btn-outline-dark w-100 action-btn"><i class="fa-solid fa-signal text-info"></i> ONU Power</button></div>`:'';
    document.getElementById("actionButtonsGrid").innerHTML=`
        <div class="col-6"><a href="/admin?edit_id=${{d.id}}" class="btn btn-outline-primary w-100 action-btn"><i class="fa-solid fa-pen-to-square"></i> Edit</a></div>
        <div class="col-6"><button onclick="runAjaxAction('/admin/toggle-suspend/${{d.id}}','toggle',${{d.id}})" class="btn btn-outline-warning w-100 action-btn">${{suspendLabel}}</button></div>
        <div class="col-6"><button onclick="runAjaxAction('/admin/quick-extend/${{d.id}}','extend',${{d.id}})" class="btn btn-outline-success w-100 action-btn"><i class="fa-solid fa-calendar-plus"></i> Recharge (+30d)</button></div>
        <div class="col-6"><button onclick="runAjaxAction('/admin/kick/${{encodeURIComponent(d.username)}}','kick',${{d.id}})" class="btn btn-outline-info w-100 action-btn"><i class="fa-solid fa-plug-circle-xmark"></i> Disconnect</button></div>
        <div class="col-6"><button onclick="actionModalInstance.hide();openLiveSpeed('${{d.username}}','${{d.name}}')" class="btn btn-outline-primary w-100 action-btn"><i class="fa-solid fa-chart-line"></i> Live Speed</button></div>
        <div class="col-6">${{macBtn}}</div>${{routerBtn}}${{onuBtn}}
        <div class="col-6"><a href="/?query=${{encodeURIComponent(d.username)}}" target="_blank" class="btn btn-outline-secondary w-100 action-btn"><i class="fa-solid fa-arrow-up-right-from-square"></i> Portal</a></div>
        <div class="col-12 mt-2"><button onclick="if(confirm('আপনি কি নিশ্চিত এই গ্রাহককে মুছে ফেলতে চান?'))runAjaxAction('/admin/delete/${{d.id}}','delete',${{d.id}})" class="btn btn-outline-danger w-100 action-btn"><i class="fa-solid fa-trash"></i> Delete Account</button></div>`;
    actionModalInstance=new bootstrap.Modal(document.getElementById("actionModal"));actionModalInstance.show();
}}
function openLiveSpeedBtn(btn){{openLiveSpeed(btn.dataset.username,btn.dataset.name);}}
function formatBps(bps){{bps=Number(bps)||0;if(bps<=0)return "0 bps";if(bps<1000)return bps.toFixed(0)+" bps";if(bps<1000000)return (bps/1000).toFixed(2).replace(/\\.00$/,"")+" Kbps";return (bps/1000000).toFixed(2).replace(/\\.00$/,"")+" Mbps";}}
let speedTimer=null,speedChartObj=null,speedSid=0,speedAbort=null;
function initSpeedChart(){{
    const ctx=document.getElementById("speedChart").getContext("2d");
    const gUl=ctx.createLinearGradient(0,0,0,200);gUl.addColorStop(0,"rgba(239,68,68,0.28)");gUl.addColorStop(1,"rgba(239,68,68,0.0)");
    const gDl=ctx.createLinearGradient(0,0,0,200);gDl.addColorStop(0,"rgba(34,197,94,0.28)");gDl.addColorStop(1,"rgba(34,197,94,0.0)");
    if(speedChartObj)speedChartObj.destroy();
    speedChartObj=new Chart(ctx,{{type:"line",data:{{labels:[],datasets:[{{label:"Upload",data:[],borderColor:"#ef4444",backgroundColor:gUl,borderWidth:2.5,tension:0.35,fill:true,pointRadius:0}},{{label:"Download",data:[],borderColor:"#22c55e",backgroundColor:gDl,borderWidth:2.5,tension:0.35,fill:true,pointRadius:0}}]}},options:{{responsive:true,maintainAspectRatio:false,animation:false,plugins:{{legend:{{display:false}}}},scales:{{x:{{grid:{{display:false}},ticks:{{maxTicksLimit:6,color:"#64748b",font:{{size:11}}}}}},y:{{beginAtZero:true,border:{{display:false,dash:[4,4]}},grid:{{color:"#e2e8f0",tickBorderDash:[4,4]}},ticks:{{maxTicksLimit:5,color:"#64748b",font:{{size:11}},callback:v=>v===0?"0":formatBps(v)}}}}}}}}}});
}}
function stopSpeedMonitor(){{speedSid++;if(speedTimer){{clearTimeout(speedTimer);speedTimer=null;}}if(speedAbort){{speedAbort.abort();speedAbort=null;}}}}
function openLiveSpeed(u,n){{stopSpeedMonitor();const mySid=speedSid;document.getElementById("speedUserLabel").innerText=n+" ("+u+")";document.getElementById("dlText").innerText="লোড হচ্ছে...";document.getElementById("ulText").innerText="লোড হচ্ছে...";initSpeedChart();new bootstrap.Modal(document.getElementById("speedModal")).show();pollSpeedLoop(u,mySid);}}
async function pollSpeedLoop(u,mySid){{
    if(mySid!==speedSid)return;
    if(document.hidden){{speedTimer=setTimeout(()=>pollSpeedLoop(u,mySid),1000);return;}}
    speedAbort=new AbortController();
    try{{const r=await fetch('/api/live-speed/'+encodeURIComponent(u),{{signal:speedAbort.signal}});if(mySid!==speedSid)return;const d=await r.json();const dl=d.dl_bps!==undefined?d.dl_bps:Math.round((d.rx_mbps||0)*1000000);const ul=d.ul_bps!==undefined?d.ul_bps:Math.round((d.tx_mbps||0)*1000000);document.getElementById("dlText").innerText=formatBps(dl);document.getElementById("ulText").innerText=formatBps(ul);const sb=document.getElementById("speedOnlineStatus");sb.className=d.online?"badge bg-success ms-2":"badge bg-secondary ms-2";sb.innerText=d.online?"● Live":"○ Offline";if(speedChartObj){{const t=new Date().toLocaleTimeString('en-GB',{{hour12:false}});speedChartObj.data.labels.push(t);speedChartObj.data.datasets[0].data.push(ul);speedChartObj.data.datasets[1].data.push(dl);if(speedChartObj.data.labels.length>20){{speedChartObj.data.labels.shift();speedChartObj.data.datasets[0].data.shift();speedChartObj.data.datasets[1].data.shift();}}speedChartObj.update('none');}}}}catch(e){{if(e.name==="AbortError")return;}}
    if(mySid===speedSid)speedTimer=setTimeout(()=>pollSpeedLoop(u,mySid),700);
}}
document.getElementById("speedModal").addEventListener('hidden.bs.modal',stopSpeedMonitor);
async function openOpticalModal(pon,onuid,sn){{
    const b=document.getElementById("opticalModalBody");b.innerHTML='<div class="text-center py-4"><div class="spinner-border text-primary"></div><div class="mt-2">লোড হচ্ছে...</div></div>';
    new bootstrap.Modal(document.getElementById("opticalModal")).show();
    try{{const r=await fetch(`/api/olt/optical?pon_id=${{pon}}&onu_id=${{onuid}}`);const d=await r.json();if(d.error){{b.innerHTML=`<div class="alert alert-danger">${{d.error}}</div>`;return;}}
    let sb='<span class="badge bg-secondary">Unknown</span>';if(d.rx_dbm!==null&&d.rx_dbm!==undefined){{sb=d.rx_dbm>=-25?'<span class="badge bg-success">ভালো (Good)</span>':(d.rx_dbm>=-27.5?'<span class="badge bg-warning text-dark">দুর্বল হচ্ছে</span>':'<span class="badge bg-danger">খুব দুর্বল / Critical</span>');}}
    b.innerHTML=`<div class="mb-2"><b>ONU:</b> GPON0/${{pon}}:${{onuid}} ${{sn?'('+sn+')':''}} ${{sb}}</div><table class="table table-bordered table-sm mb-0"><tr><th>Rx Power</th><td class="fw-bold text-primary">${{d.rx_power}}</td></tr><tr><th>Tx Power</th><td>${{d.tx_power}}</td></tr><tr><th>Distance</th><td>${{d.distance}}</td></tr><tr><th>Temperature</th><td>${{d.temperature}}</td></tr><tr><th>Voltage / Bias</th><td>${{d.voltage}} / ${{d.bias_current}}</td></tr></table>`;}}catch(e){{b.innerHTML=`<div class="alert alert-danger">${{e}}</div>`;}}
}}
let routerModalInstance=null;
function setRlPort(p,s){{document.getElementById("rlPort").value=p;document.getElementById("rlScheme").value=s;}}
function copyRlPass(){{const v=document.getElementById("rlPass").value;if(!v)return;navigator.clipboard.writeText(v).then(()=>showToast("পাসওয়ার্ড কপি হয়েছে!",true));}}
function openRouterModal(btn){{
    const d=btn.dataset;
    document.getElementById("rlCustId").value=d.id;
    document.getElementById("rlCustName").innerText=d.name||d.username;
    document.getElementById("rlCustUser").innerText=d.username;
    document.getElementById("rlCustIp").innerText=d.ip||"Offline";
    document.getElementById("rlPort").value=d.rport||"8080";
    document.getElementById("rlScheme").value=d.rscheme||"http";
    document.getElementById("rlPass").value=d.rpass||"";
    document.getElementById("rlResult").innerHTML="";
    routerModalInstance=new bootstrap.Modal(document.getElementById("routerLoginModal"));routerModalInstance.show();
}}
async function connectCustomerRouter(){{
    const cid=document.getElementById("rlCustId").value;
    const port=document.getElementById("rlPort").value||"8080";
    const scheme=document.getElementById("rlScheme").value||"http";
    const pass=document.getElementById("rlPass").value||"";
    const btn=document.getElementById("rlConnectBtn");
    const resBox=document.getElementById("rlResult");
    btn.disabled=true;btn.innerHTML='সংযোগ সেট হচ্ছে...';
    resBox.innerHTML="";
    try{{
        const fd=new FormData();fd.append("port",port);fd.append("scheme",scheme);fd.append("router_pass",pass);
        const r=await fetch(`/admin/router-access/connect/${{cid}}`,{{method:"POST",body:fd}});
        const d=await r.json();
        if(!d.ok){{resBox.innerHTML=`<div class="alert alert-danger py-2 small">${{d.error||"সমস্যা হয়েছে!"}}</div>`;return;}}
        if(pass){{try{{await navigator.clipboard.writeText(pass);}}catch(e){{}}}}
        const card=document.getElementById("cust-card-"+cid);
        if(card){{card.querySelectorAll("[data-rport]").forEach(el=>{{el.dataset.rport=d.port;el.dataset.rscheme=d.scheme;el.dataset.rpass=pass;}});}}
        resBox.innerHTML=`<div class="alert ${{d.probe_ok?"alert-success":"alert-warning"}} py-2 small">${{d.probe_ok?"✅ রাউটার প্রস্তুত":"⚠️ NAT সেট হয়েছে, তবে রাউটার রেসপন্স করেনি"}} (${{d.ip}}:${{d.port}}) — ${{d.probe_msg||""}}<div class="mt-2 d-flex gap-2"><a href="${{d.proxy_url}}" target="_blank" class="btn btn-sm btn-success fw-bold flex-fill">রাউটার খুলুন (Mobile/HTTPS) ➔</a><a href="${{d.direct_url}}" target="_blank" class="btn btn-sm btn-outline-secondary fw-bold">Direct</a></div></div>`;
        if(d.probe_ok)window.open(d.proxy_url,"_blank");
    }}catch(e){{resBox.innerHTML=`<div class="alert alert-danger py-2 small">নেটওয়ার্ক ত্রুটি!</div>`;}}
    finally{{btn.disabled=false;btn.innerHTML='<i class="fa-solid fa-up-right-from-square me-1"></i> কানেক্ট ও রাউটার খুলুন';}}
}}
async function restoreOltAccess(){{
    try{{
        const r=await fetch("/admin/router-access/restore",{{method:"POST",headers:{{"X-Ajax":"1"}}}});
        const d=await r.json();
        if(d.ok){{showToast("OLT পোর্ট পুনরায় চালু হয়েছে!",true);const b=document.getElementById("routerActiveBanner");if(b)b.remove();const rbox=document.getElementById("rlResult");if(rbox)rbox.innerHTML='<div class="alert alert-info py-2 small">OLT পোর্ট পুনরায় চালু করা হয়েছে।</div>';}}
        else{{showToast(d.error||"ব্যর্থ!",false);}}
    }}catch(e){{showToast("নেটওয়ার্ক ত্রুটি!",false);}}
}}
</script></body></html>"""


@router.get("/admin/payments", response_class=HTMLResponse)
def payments_history_page(request: Request, msg: Optional[str] = None):
    if not core.is_authenticated(request):
        return RedirectResponse(url="/login")

    company = core.h(core.get_company_name())
    stats = database.get_stats()
    payments = database.get_recent_payments(500)
    used_cnt = sum(1 for p in payments if p["status"] == "used")
    unused_cnt = len(payments) - used_cnt

    pay_rows = ""
    for p in payments:
        st = p["status"]
        ub = '<span class="badge bg-secondary">Used</span>' if st == "used" else '<span class="badge bg-success">Unused</span>'
        del_btn = f'<a href="/admin/delete-payment/{p["id"]}" onclick="return confirm(\'এই পেমেন্ট রেকর্ডটি মুছে ফেলবেন?\');" class="btn btn-sm btn-outline-danger py-0 px-2"><i class="fa-solid fa-trash"></i></a>'
        s_blob = core.h(f"{p['trx_id']} {p.get('sender_phone','')} {p.get('used_by') or ''} {p.get('raw_sms','')}".lower())
        pay_rows += f"""
        <tr class="pay-row" data-status="{core.h(st)}" data-search="{s_blob}">
            <td><b>{core.h(p['trx_id'])}</b></td>
            <td><b class="text-success">{p['amount']} ৳</b></td>
            <td>{core.h(p.get('sender_phone',''))}</td>
            <td><small>{core.h(p.get('received_at',''))}</small></td>
            <td>{ub}</td>
            <td><b>{core.h(p.get('used_by') or '-')}</b></td>
            <td><small>{core.h(p.get('used_at') or '-')}</small></td>
            <td>{del_btn}</td>
        </tr>"""

    msg_html = f'<div class="alert alert-info alert-dismissible fade show">{core.h(msg)}<button type="button" class="btn-close" data-bs-dismiss="alert"></button></div>' if msg else ""

    return f"""<!DOCTYPE html><html lang="bn"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{company} - পেমেন্ট হিস্ট্রি</title>
<link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.4.0/css/all.min.css">
<style>body{{background:#eef2f6;font-family:'Segoe UI',sans-serif;}}.card{{border-radius:12px;}}</style>
</head><body class="p-2 p-md-4"><div class="container-fluid">
    {core.admin_navbar("payments")} {msg_html}
    <div class="row g-3 mb-4">
        <div class="col-6 col-md-3"><div class="card p-3 bg-dark text-white border-0"><small class="opacity-75">মোট কালেকশন</small><h3 class="fw-bold mb-0">{stats['total_revenue']} ৳</h3></div></div>
        <div class="col-6 col-md-3"><div class="card p-3 bg-primary text-white border-0"><small class="opacity-75">আজকের কালেকশন</small><h3 class="fw-bold mb-0">{stats['today_revenue']} ৳</h3></div></div>
        <div class="col-6 col-md-3"><div class="card p-3 bg-secondary text-white border-0"><small class="opacity-75">ব্যবহৃত (Used)</small><h3 class="fw-bold mb-0">{used_cnt} টি</h3></div></div>
        <div class="col-6 col-md-3"><div class="card p-3 bg-success text-white border-0"><small class="opacity-75">অব্যবহৃত (Unused)</small><h3 class="fw-bold mb-0">{unused_cnt} টি</h3></div></div>
    </div>
    <div class="card p-3 mb-3 border-0 shadow-sm">
        <div class="d-flex flex-wrap justify-content-between align-items-center gap-2">
            <div class="btn-group">
                <button class="btn btn-sm btn-primary fw-bold" onclick="setFilter('all', this)">সব ({len(payments)})</button>
                <button class="btn btn-sm btn-outline-secondary fw-bold" onclick="setFilter('used', this)">Used ({used_cnt})</button>
                <button class="btn btn-sm btn-outline-success fw-bold" onclick="setFilter('unused', this)">Unused ({unused_cnt})</button>
            </div>
            <input type="text" id="paySearch" class="form-control" style="max-width:340px;" placeholder="TrxID, নম্বর বা ইউজার দিয়ে খুঁজুন..." onkeyup="filterPayments()">
        </div>
    </div>
    <div class="card border-0 shadow-sm"><div class="table-responsive"><table class="table table-hover align-middle mb-0">
        <thead class="table-light"><tr><th>TrxID</th><th>টাকা</th><th>নম্বর</th><th>SMS সময়</th><th>স্ট্যাটাস</th><th>ইউজার</th><th>ব্যবহারের সময়</th><th></th></tr></thead>
        <tbody>{pay_rows or '<tr><td colspan="8" class="text-center py-4 text-muted">কোনো পেমেন্ট হিস্ট্রি নেই</td></tr>'}</tbody>
    </table></div></div>
</div>
<script src="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/js/bootstrap.bundle.min.js"></script>
<script>
let curStatus='all';
function setFilter(st,btn){{curStatus=st;btn.parentElement.querySelectorAll('button').forEach(b=>b.classList.remove('active'));btn.classList.add('active');filterPayments();}}
function filterPayments(){{
    const q=document.getElementById('paySearch').value.toLowerCase();
    document.querySelectorAll('.pay-row').forEach(r=>{{
        const okSt=(curStatus==='all'||r.dataset.status===curStatus);
        const okQ=r.dataset.search.includes(q);
        r.style.display=(okSt&&okQ)?'':'none';
    }});
}}
</script></body></html>"""


@router.get("/admin/delete-payment/{pay_id}")
def delete_payment_action(request: Request, pay_id: int):
    if not core.is_authenticated(request):
        return RedirectResponse(url="/login")
    conn = database.get_db()
    cur = conn.cursor()
    cur.execute(database._q("DELETE FROM payments WHERE id = ?"), (int(pay_id),))
    conn.commit()
    conn.close()
    return RedirectResponse(url="/admin/payments?msg=পেমেন্ট+রেকর্ড+মুছে+ফেলা+হয়েছে!", status_code=303)


@router.post("/admin/create-customer")
def create_customer_action(request: Request, background_tasks: BackgroundTasks, username: str = Form(...), password: str = Form(...), name: str = Form(""), phone: str = Form(""), package_name: str = Form("25 Mbps"), package_price: int = Form(525), profile: str = Form("default"), days_valid: int = Form(30)):
    if not core.is_authenticated(request): return RedirectResponse(url="/login")
    ok, _ = database.create_customer(username, password, name, phone, package_name, package_price, profile, days_valid)
    if ok: background_tasks.add_task(core.sync_secret_to_mikrotik, username, password, profile)
    return RedirectResponse(url="/admin", status_code=303)


@router.post("/admin/update-customer")
def update_customer_action(request: Request, background_tasks: BackgroundTasks, cust_id: int = Form(...), name: str = Form(""), phone: str = Form(""), password: str = Form(...), package_name: str = Form("25 Mbps"), package_price: int = Form(525), profile: str = Form("default"), expiry_date: str = Form(...), status: str = Form("active")):
    if not core.is_authenticated(request): return RedirectResponse(url="/login")
    database.update_customer_full(cust_id, name, phone, password, package_name, package_price, profile, expiry_date, status)
    cust = database.get_customer_by_id(cust_id)
    if cust:
        background_tasks.add_task(core.sync_secret_to_mikrotik, cust["username"], password, profile)
        if status == "active":
            core.mark_recently_unblocked(cust["username"])
        background_tasks.add_task(core.unblock_in_mikrotik if status == "active" else core.block_in_mikrotik, cust["username"])
    return RedirectResponse(url="/admin", status_code=303)


@router.get("/admin/quick-extend/{cust_id}")
def quick_extend_action(request: Request, background_tasks: BackgroundTasks, cust_id: int):
    if not core.is_authenticated(request): return RedirectResponse(url="/login")
    username, new_exp = database.extend_customer(cust_id, days=30)
    if username:
        core.mark_recently_unblocked(username)
        background_tasks.add_task(core.unblock_in_mikrotik, username)
    if request.headers.get("x-ajax") == "1":
        tl, tc, sl, sc = core.calculate_expiry_label(new_exp or "", "active")
        try: exp_fmt = datetime.datetime.strptime(new_exp[:19], "%Y-%m-%d %H:%M:%S").strftime("%b %d %Y %H:%M")
        except Exception: exp_fmt = new_exp or ""
        return JSONResponse({"ok": True, "status": "active", "expiry": exp_fmt, "status_html": f'<span class="badge {sc} rounded-pill">{sl}</span> <span class="badge {tc} rounded-pill">⌛ {tl}</span>', "msg": "৩০ দিন রিচার্জ সফল হয়েছে!"})
    return RedirectResponse(url="/admin", status_code=303)


@router.get("/admin/toggle-suspend/{cust_id}")
def toggle_suspend_action(request: Request, background_tasks: BackgroundTasks, cust_id: int):
    if not core.is_authenticated(request): return RedirectResponse(url="/login")
    cust = database.get_customer_by_id(cust_id)
    ns = "active"
    if cust:
        ns = "expired" if cust["status"] == "active" else "active"
        database.update_customer_full(cust_id, cust["name"], cust["phone"], cust["password"], cust["package_name"], cust["package_price"], cust["profile"], cust["expiry_date"], ns)
        if ns == "active":
            core.mark_recently_unblocked(cust["username"])
        background_tasks.add_task(core.unblock_in_mikrotik if ns == "active" else core.block_in_mikrotik, cust["username"])
    if request.headers.get("x-ajax") == "1":
        tl, tc, sl, sc = core.calculate_expiry_label(cust["expiry_date"] if cust else "", ns)
        return JSONResponse({"ok": True, "status": ns, "status_html": f'<span class="badge {sc} rounded-pill">{sl}</span> <span class="badge {tc} rounded-pill">⌛ {tl}</span>', "msg": "নেট চালু করা হয়েছে!" if ns == "active" else "নেট বন্ধ করা হয়েছে!"})
    return RedirectResponse(url="/admin", status_code=303)


@router.get("/admin/kick/{username}")
def kick_user_action(request: Request, username: str):
    if not core.is_authenticated(request): return RedirectResponse(url="/login")
    try:
        api = core.get_mikrotik_conn(); api.kick_user(username); api.close()
    except Exception as e:
        if request.headers.get("x-ajax") == "1": return JSONResponse({"ok": False, "error": str(e)})
    if request.headers.get("x-ajax") == "1":
        return JSONResponse({"ok": True, "msg": f"{username} ডিসকানেক্ট করা হয়েছে!"})
    return RedirectResponse(url="/admin", status_code=303)


@router.get("/admin/bind-mac/{cust_id}")
def bind_mac_action(request: Request, cust_id: int, mac: str = "", unbind: int = 0):
    if not core.is_authenticated(request): return RedirectResponse(url="/login")
    cust = database.get_customer_by_id(cust_id)
    if cust:
        tmac = "" if unbind else mac.strip()
        try:
            api = core.get_mikrotik_conn(); api.bind_mac(cust["username"], tmac); api.close()
            database.update_customer_mac(cust_id, tmac)
        except Exception as e:
            if request.headers.get("x-ajax") == "1": return JSONResponse({"ok": False, "error": str(e)})
            return RedirectResponse(url=f"/admin?msg=MAC+Bind+ত্রুটি:+{e}", status_code=303)
    if request.headers.get("x-ajax") == "1":
        return JSONResponse({"ok": True, "bound": not bool(unbind), "mac": "" if unbind else mac.strip(), "msg": "MAC Unbind হয়েছে!" if unbind else "MAC Bind হয়েছে!"})
    return RedirectResponse(url="/admin", status_code=303)


@router.get("/admin/delete/{cust_id}")
def delete_customer_action(request: Request, background_tasks: BackgroundTasks, cust_id: int):
    if not core.is_authenticated(request): return RedirectResponse(url="/login")
    username = database.delete_customer(cust_id)
    if username: background_tasks.add_task(core.delete_secret_from_mikrotik, username)
    if request.headers.get("x-ajax") == "1":
        return JSONResponse({"ok": True, "msg": "গ্রাহক মুছে ফেলা হয়েছে!"})
    return RedirectResponse(url="/admin", status_code=303)


@router.get("/admin/sync-mikrotik")
def sync_mikrotik_users(request: Request):
    if not core.is_authenticated(request): return RedirectResponse(url="/login")
    try:
        api = core.get_mikrotik_conn(); secrets_list = api.get_all_secrets(); api.close()
        added = database.upsert_synced_secrets(secrets_list)
        return RedirectResponse(url=f"/admin?msg=MikroTik+থেকে+{len(secrets_list)}+টি+পাওয়া+গেছে,+নতুন+{added}+জন+যুক্ত+হয়েছে।", status_code=303)
    except Exception as e:
        return RedirectResponse(url=f"/admin?msg=MikroTik+সিঙ্ক+ব্যর্থ:+{e}", status_code=303)


@router.get("/admin/router-access/open/{cust_id}")
def router_access_open_auto(request: Request, cust_id: int):
    if not core.is_authenticated(request):
        return RedirectResponse(url="/login")
    cust = database.get_customer_by_id(cust_id)
    if not cust:
        return HTMLResponse("<h3>গ্রাহক পাওয়া যায়নি!</h3><a href='/admin'>ড্যাশবোর্ডে ফিরে যান</a>", status_code=404)
    try:
        core.auto_connect_customer_router(cust, ttl_seconds=600)
        return RedirectResponse(url="/rproxy/", status_code=302)
    except Exception as e:
        dname = core.h(cust.get("name") or cust["username"])
        return HTMLResponse(
            f"""<!DOCTYPE html><html lang="bn"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
            <title>রাউটার সংযোগ</title><link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet"></head>
            <body class="bg-light p-3 p-md-5"><div class="container" style="max-width:480px;"><div class="card border-0 shadow-sm p-4">
            <h5 class="fw-bold text-danger mb-2">রাউটারে ঢোকা যায়নি ({dname})</h5>
            <p class="small text-secondary mb-3">{core.h(str(e))}</p>
            <form method="POST" action="/admin/router-access/open-custom/{cust_id}" class="border-top pt-3">
                <p class="small fw-bold mb-2">অস্বাভাবিক কোনো কাস্টম পোর্ট থাকলে নিচে দিয়ে চেষ্টা করুন:</p>
                <div class="row g-2 mb-2">
                    <div class="col-6"><input type="number" name="port" class="form-control" placeholder="Port (যেমন 8080)" value="{int(cust.get('router_port') or 8080)}" required></div>
                    <div class="col-6"><select name="scheme" class="form-select"><option value="http">HTTP</option><option value="https">HTTPS</option></select></div>
                </div>
                <button type="submit" class="btn btn-primary w-100 fw-bold mb-2">কাস্টম পোর্টে চেষ্টা করুন</button>
            </form>
            <a href="/admin" class="btn btn-outline-secondary w-100">ড্যাশবোর্ডে ফিরে যান</a>
            </div></div></body></html>""",
            status_code=502,
        )


@router.post("/admin/router-access/open-custom/{cust_id}")
def router_access_open_custom(request: Request, cust_id: int, port: int = Form(8080), scheme: str = Form("http")):
    if not core.is_authenticated(request):
        return RedirectResponse(url="/login")
    cust = database.get_customer_by_id(cust_id)
    if not cust:
        return RedirectResponse(url="/admin", status_code=303)
    try:
        api = core.get_mikrotik_conn()
        try:
            actives = api.get_active_pppoe_simple()
        finally:
            api.close()
        uname_l = cust["username"].strip().lower()
        act = next((v for k, v in actives.items() if k.strip().lower() == uname_l), None)
        if not act or not act.get("address") or act["address"] == "0.0.0.0":
            raise ValueError("গ্রাহক এখন অফলাইন আছেন!")
        database.update_customer_router_info(cust_id, port, scheme, cust.get("router_pass") or "")
        core.activate_customer_router_forward(cust["username"], act["address"], port, scheme, ttl_seconds=600)
        return RedirectResponse(url="/rproxy/", status_code=302)
    except Exception as e:
        return HTMLResponse(f"<div style='padding:24px;font-family:sans-serif;'><h4>সংযোগ ব্যর্থ</h4><p>{core.h(str(e))}</p><a href='/admin'>ফিরে যান</a></div>", status_code=502)


@router.post("/admin/router-access/connect/{cust_id}")
def router_access_connect(request: Request, cust_id: int, port: int = Form(8080), scheme: str = Form("http"), router_pass: str = Form("")):
    if not core.is_authenticated(request):
        return JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)
    cust = database.get_customer_by_id(cust_id)
    if not cust:
        return JSONResponse({"ok": False, "error": "গ্রাহক পাওয়া যায়নি!"})
    try:
        database.update_customer_router_info(cust_id, port, scheme, router_pass)
        api = core.get_mikrotik_conn()
        try:
            actives = api.get_active_pppoe_simple()
        finally:
            api.close()
        uname_l = cust["username"].strip().lower()
        act = next((v for k, v in actives.items() if k.strip().lower() == uname_l), None)
        if not act or not act.get("address") or act["address"] == "0.0.0.0":
            return JSONResponse({"ok": False, "error": "গ্রাহক এখন অফলাইন আছেন, তাই রাউটারে ঢোকা যাচ্ছে না!"})
        url = core.activate_customer_router_forward(cust["username"], act["address"], port, scheme, ttl_seconds=600)
        probe_ok, probe_msg = core.probe_customer_router(url, act["address"], port)
        return JSONResponse({
            "ok": True,
            "url": "/rproxy/",
            "proxy_url": "/rproxy/",
            "direct_url": url,
            "probe_ok": probe_ok,
            "probe_msg": probe_msg,
            "ip": act["address"],
            "port": int(port),
            "scheme": scheme,
        })
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)})


def _rewrite_proxy_location(loc: str, ra_state: dict) -> str:
    loc = (loc or "").strip()
    if not loc:
        return "/rproxy/"
    if loc.startswith("/rproxy"):
        return loc
    if loc.startswith("/"):
        return "/rproxy" + loc
    parsed = urlparse(loc)
    ext_host, _ = core.get_remote_web_host_port()
    if parsed.hostname in (ra_state.get("ip"), ext_host, "192.168.0.1", "192.168.1.1", "tplinkwifi.net", "tendawifi.com"):
        path = parsed.path or "/"
        q = f"?{parsed.query}" if parsed.query else ""
        return "/rproxy" + (path if path.startswith("/") else "/" + path) + q
    return loc


_RPROXY_SHIM = """<script>
(function(){
  function px(u){
    if(typeof u!=="string")return u;
    if(u.startsWith("/rproxy/")||u==="/rproxy")return u;
    if(u.startsWith("//"))return u;
    if(u.startsWith("/"))return "/rproxy"+u;
    try{var p=new URL(u,location.href);if(p.origin===location.origin&&!p.pathname.startsWith("/rproxy")){return "/rproxy"+p.pathname+p.search+p.hash;}}catch(e){}
    return u;
  }
  var of=window.fetch;
  if(of){window.fetch=function(i,init){if(typeof i==="string")i=px(i);else if(i&&i.url)i=new Request(px(i.url),i);return of.call(this,i,init);};}
  var xo=XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open=function(m,u){var a=[].slice.call(arguments);a[1]=px(u);return xo.apply(this,a);};
})();
</script>"""


@router.api_route("/rproxy", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"])
async def router_reverse_proxy_noslash():
    return RedirectResponse(url="/rproxy/", status_code=302)


@router.api_route("/rproxy/", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"])
@router.api_route("/rproxy/{rest:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"])
async def router_reverse_proxy(request: Request, rest: str = ""):
    if not core.is_authenticated(request):
        return RedirectResponse(url="/login")
    ra_state = core.get_router_access_state()
    if not ra_state:
        return HTMLResponse(
            '<html><body style="font-family:sans-serif;padding:30px;text-align:center;"><h3>রাউটার সেশন শেষ হয়েছে!</h3><p>অ্যাডমিন ড্যাশবোর্ড থেকে আবার <b>Router</b> বাটনে ক্লিক করুন।</p><a href="/admin">ড্যাশবোর্ডে ফিরে যান</a></body></html>',
            status_code=400,
        )

    ext_host, ext_port = core.get_remote_web_host_port()
    t_ip = ra_state["ip"]
    t_port = int(ra_state.get("port") or 8080)
    t_scheme = ra_state.get("scheme") or "http"
    host_hdr = f"{t_ip}:{t_port}" if t_port not in (80, 443) else t_ip
    origin_hdr = f"{t_scheme}://{host_hdr}"

    path_part = f"/{rest}" if rest else "/"
    cur_scheme = t_scheme
    cur_path = path_part + (f"?{request.url.query}" if request.url.query else "")

    ref_hdr = request.headers.get("referer") or ""
    ref_path = path_part
    if "/rproxy/" in ref_hdr:
        ref_path = "/" + ref_hdr.split("/rproxy/", 1)[1].split("#", 1)[0]
    fwd_headers = {"Host": host_hdr, "Origin": origin_hdr, "Referer": f"{origin_hdr}{ref_path}", "Connection": "close"}
    for hk in ("accept", "accept-language", "content-type", "authorization", "user-agent", "x-requested-with"):
        if hk in request.headers:
            fwd_headers[hk] = request.headers[hk]
    fwd_cookies = {k: v for k, v in request.cookies.items() if k != core.COOKIE_NAME}

    body = await request.body()
    upstream = None
    visited_hops = set()
    req_method = request.method
    req_data = body if body else None

    def _do_upstream(m, u, hdrs, cks, data):
        with core.get_router_http_session() as s:
            return s.request(
                method=m,
                url=u,
                headers=hdrs,
                cookies=cks,
                data=data,
                timeout=(4, 8),
                verify=False,
                allow_redirects=False,
            )

    for _hop in range(3):
        target_url = f"{cur_scheme}://{ext_host}:{ext_port}{cur_path}"
        hop_key = (req_method, target_url)
        visited_hops.add(hop_key)
        try:
            upstream = await asyncio.to_thread(_do_upstream, req_method, target_url, dict(fwd_headers), dict(fwd_cookies), req_data)
        except Exception as e:
            return HTMLResponse(
                f'<html><body style="font-family:sans-serif;padding:30px;"><h3>রাউটারে সংযোগ হয়নি</h3><p>{core.h(str(e))}</p><p class="small">কাস্টমারের রাউটারে Remote Management ({t_port}) চালু আছে কি না দেখুন।</p><a href="/admin">ফিরে যান</a></body></html>',
                status_code=502,
            )

        if upstream.status_code not in (301, 302, 303, 307, 308):
            break

        loc = (upstream.headers.get("location") or "").strip()
        if not loc:
            return HTMLResponse(
                f'<html><body style="font-family:sans-serif;padding:30px;"><h3>রাউটার থেকে খালি রিডাইরেক্ট ({upstream.status_code})</h3><p>URL: <code>{core.h(target_url)}</code></p><p>সম্ভবত রাউটারের পোর্ট ({t_port}) বা প্রোটোকল ({cur_scheme.upper()}) পরিবর্তন করতে হবে (যেমন Port 80 বা 443 + HTTPS)।</p><a href="/admin">ড্যাশবোর্ডে ফিরে যান</a></body></html>',
                status_code=502,
            )

        parsed_loc = urlparse(loc)
        next_scheme = parsed_loc.scheme.lower() if parsed_loc.scheme else cur_scheme
        next_port = parsed_loc.port or (443 if (parsed_loc.scheme and next_scheme == "https") else (80 if parsed_loc.scheme else t_port))
        if (parsed_loc.scheme or parsed_loc.port) and (next_port != t_port or next_scheme != cur_scheme) and parsed_loc.hostname in (t_ip, ext_host, "192.168.0.1", "192.168.1.1"):
            ra_state = core.switch_customer_router_port(ra_state, next_port, next_scheme)
            t_port = int(ra_state["port"])
            t_scheme = ra_state["scheme"]
            host_hdr = f"{t_ip}:{t_port}" if t_port not in (80, 443) else t_ip
            origin_hdr = f"{t_scheme}://{host_hdr}"
            fwd_headers["Host"] = host_hdr
            fwd_headers["Origin"] = origin_hdr
            fwd_headers["Referer"] = f"{origin_hdr}{path_part}"
            p = parsed_loc.path or "/"
            cur_scheme = next_scheme
            cur_path = (p if p.startswith("/") else "/" + p) + (f"?{parsed_loc.query}" if parsed_loc.query else "")
            for ck, cv in upstream.cookies.items():
                fwd_cookies[ck] = cv
            if upstream.status_code in (301, 302, 303):
                req_method = "GET"
                req_data = None
            continue

        if not parsed_loc.scheme and loc.startswith("/"):
            next_path = loc
        elif parsed_loc.hostname in (t_ip, ext_host, "192.168.0.1", "192.168.1.1", "tplinkwifi.net", "tendawifi.com"):
            p = parsed_loc.path or "/"
            next_path = (p if p.startswith("/") else "/" + p) + (f"?{parsed_loc.query}" if parsed_loc.query else "")
        else:
            break

        next_url = f"{next_scheme}://{ext_host}:{ext_port}{next_path}"
        if (req_method if upstream.status_code in (307, 308) else "GET", next_url) in visited_hops:
            if next_scheme == "http" and cur_scheme == "http":
                # Some routers require https on the same forwarded port
                cur_scheme = "https"
                cur_path = next_path
                continue
            return HTMLResponse(
                f'<html><body style="font-family:sans-serif;padding:30px;"><h3>রাউটার নিজেই রিডাইরেক্ট লুপ তৈরি করেছে ({upstream.status_code})</h3><p>Location: <code>{core.h(loc)}</code></p><p>ড্যাশবোর্ডের <b>Router</b> মেনু থেকে Port <b>80</b> বা <b>443 (HTTPS)</b> দিয়ে চেষ্টা করুন।</p><a href="/admin">ড্যাশবোর্ডে ফিরে যান</a></body></html>',
                status_code=502,
            )

        for ck, cv in upstream.cookies.items():
            fwd_cookies[ck] = cv
        cur_scheme = next_scheme
        cur_path = next_path
        if upstream.status_code in (301, 302, 303):
            req_method = "GET"
            req_data = None

    resp_headers = {"X-Proxy-Source": "rproxy"}
    for k, v in upstream.headers.items():
        kl = k.lower()
        if kl in ("content-length", "transfer-encoding", "content-encoding", "connection", "set-cookie", "strict-transport-security", "content-security-policy", "x-frame-options"):
            continue
        if kl == "location":
            resp_headers["Location"] = _rewrite_proxy_location(v, ra_state)
        else:
            resp_headers[k] = v

    ctype = (upstream.headers.get("content-type") or "").lower()
    content = upstream.content
    if "text/html" in ctype:
        text = upstream.content.decode("utf-8", errors="replace")
        text = re.sub(r'((?:href|src|action)\s*=\s*["\'])/(?!rproxy/|/)', r'\1/rproxy/', text, flags=re.IGNORECASE)
        ext_host, ext_port = core.get_remote_web_host_port()
        for pat_host in (re.escape(t_ip), re.escape(ext_host or "")):
            if pat_host:
                text = re.sub(rf'https?://{pat_host}(?::\d+)?/', '/rproxy/', text, flags=re.IGNORECASE)
        if re.search(r'<head[^>]*>', text, re.IGNORECASE):
            text = re.sub(r'(<head[^>]*>)', r'\1' + _RPROXY_SHIM, text, count=1, flags=re.IGNORECASE)
        else:
            text = _RPROXY_SHIM + text
        content = text.encode("utf-8", errors="replace")
        resp_headers["Content-Type"] = "text/html; charset=utf-8"
    elif "text/css" in ctype:
        text = upstream.content.decode("utf-8", errors="replace")
        text = re.sub(r'url\((["\']?)/(?!rproxy/|/)', r'url(\1/rproxy/', text, flags=re.IGNORECASE)
        content = text.encode("utf-8", errors="replace")

    resp = Response(content=content, status_code=upstream.status_code, headers=resp_headers)
    for ck, cv in upstream.cookies.items():
        if ck != core.COOKIE_NAME:
            resp.set_cookie(key=ck, value=cv, path="/", httponly=False, samesite="lax")
    return resp


@router.post("/admin/router-access/restore")
@router.get("/admin/router-access/restore")
def router_access_restore(request: Request):
    if not core.is_authenticated(request):
        if request.headers.get("x-ajax") == "1":
            return JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)
        return RedirectResponse(url="/login")
    try:
        core.restore_olt_forward(force=True)
        if request.headers.get("x-ajax") == "1":
            return JSONResponse({"ok": True, "msg": "OLT পোর্ট পুনরায় চালু হয়েছে!"})
        return RedirectResponse(url="/admin/olt?msg=OLT+পোর্ট+পুনরায়+চালু+হয়েছে!", status_code=303)
    except Exception as e:
        if request.headers.get("x-ajax") == "1":
            return JSONResponse({"ok": False, "error": str(e)})
        return RedirectResponse(url=f"/admin/olt?msg=OLT+রিস্টোর+ব্যর্থ:+{e}", status_code=303)
