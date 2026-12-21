import html
import hashlib
import json
import re
import secrets
import ssl
import datetime
import logging
import time
import threading
from typing import Optional
from urllib.parse import urlparse
import requests
from requests.adapters import HTTPAdapter
from fastapi import Request
from itsdangerous import URLSafeSerializer, BadSignature

import database
from mikrotik import get_router_driver
from olt import get_olt_driver, normalize_mac

logger = logging.getLogger("billing_app")
COOKIE_NAME = "admin_session"

PROFILES_CACHE = {"ts": 0.0, "data": ["default", "Profile-Line2", "Profile-Line3"]}
OLT_CACHE = {}
_RECENT_UNBLOCK = {}
_RECENT_LOCK = threading.Lock()


def mark_recently_unblocked(username: str):
    ul = (username or "").strip().lower()
    if not ul:
        return
    with _RECENT_LOCK:
        _RECENT_UNBLOCK[ul] = time.time()


def was_recently_unblocked(username: str, ttl: float = 20.0) -> bool:
    ul = (username or "").strip().lower()
    if not ul:
        return False
    now = time.time()
    with _RECENT_LOCK:
        ts = _RECENT_UNBLOCK.get(ul)
        if ts is None:
            return False
        if now - ts <= ttl:
            return True
        _RECENT_UNBLOCK.pop(ul, None)
        return False


def clear_caches():
    PROFILES_CACHE["ts"] = 0.0
    OLT_CACHE.clear()


def h(val) -> str:
    return html.escape("" if val is None else str(val), quote=True)


def get_company_name() -> str:
    return database.get_setting("company_name", "সাইফুল ডিস এন্ড ইন্টারনেট 🛜")


def get_webhook_secret() -> str:
    sec = database.get_setting("webhook_secret", "").strip()
    if not sec:
        sec = secrets.token_urlsafe(20)
        database.set_setting("webhook_secret", sec)
    return sec


def get_mikrotik_conn():
    driver = database.get_setting("router_driver", "mikrotik_api")
    host = database.get_setting("mikrotik_host", "")
    port = int(database.get_setting("mikrotik_port", "8728") or 8728)
    user = database.get_setting("mikrotik_user", "admin")
    pwd = database.get_setting("mikrotik_pass", "")
    api = get_router_driver(driver, host, port, user, pwd)
    api.connect()
    return api


def get_olt_conn():
    driver = database.get_setting("olt_driver", "vsol_gpon_web")
    url = database.get_setting("olt_url", "")
    user = database.get_setting("olt_user", "admin")
    pwd = database.get_setting("olt_pass", "")
    return get_olt_driver(driver, url, user, pwd)


def save_olt_config_task(reason: str = "Manual") -> dict:
    if not database.get_setting("olt_url", "").strip():
        return {"ok": False, "error": "OLT Web URL সেট করা নেই!"}
    if get_router_access_state():
        return {"ok": False, "error": "কাস্টমার রাউটার রিমোট অ্যাক্সেস চালু থাকায় OLT পোর্ট এখন ব্যস্ত।"}
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        get_olt_conn().save_config()
        status_txt = f"OK ({reason})"
        database.set_setting("olt_last_saved_at", now_str)
        database.set_setting("olt_last_save_status", status_txt)
        logger.info(f"OLT Flash Save OK [{reason}] at {now_str}")
        return {"ok": True, "saved_at": now_str, "status": status_txt}
    except Exception as e:
        err_txt = str(e)
        database.set_setting("olt_last_save_status", f"Failed ({reason}: {err_txt[:80]})")
        logger.error(f"OLT Flash Save failed [{reason}]: {err_txt}")
        return {"ok": False, "error": err_txt}


def _build_olt_config_snapshot(olt_data: dict) -> dict:
    snap = {}
    for o in olt_data.get("onus", []):
        key = f"{int(o.get('pon_id') or 0)}:{int(o.get('onu_id') or 0)}"
        snap[key] = {
            "sn": (o.get("sn") or "").strip().upper(),
            "desc": (o.get("description") or "").strip(),
            "profile": (o.get("profile") or "").strip(),
            "mode": (o.get("mode") or "").strip(),
            "line": (o.get("line_profile") or "").strip(),
            "srv": (o.get("service_profile") or "").strip(),
            "vlan": (o.get("vlan") or "").strip(),
        }
    return snap


def update_olt_snapshot_entry(pon_id: int, onu_id: int, linename: str, srvname: str):
    """Updates a single ONU in the saved snapshot after website VLAN change so background watcher won't double-save."""
    raw = database.get_setting("olt_config_snapshot", "").strip()
    if not raw:
        return
    try:
        snap = json.loads(raw)
        if not isinstance(snap, dict):
            return
        key = f"{int(pon_id)}:{int(onu_id)}"
        entry = snap.get(key)
        if isinstance(entry, dict):
            entry["line"] = (linename or "").strip()
            entry["srv"] = (srvname or "").strip()
            m = re.search(r'(\d+)$', (linename or "").strip())
            entry["vlan"] = m.group(1) if m else (linename or "").strip()
            database.set_setting("olt_config_snapshot", json.dumps(snap, sort_keys=True, separators=(",", ":")))
    except Exception:
        pass


def check_olt_changes_and_autosave(olt_data: dict) -> bool:
    """Compares current OLT ONU/VLAN/Profile config with last snapshot; saves to Flash ONLY if something changed."""
    if not olt_data or not olt_data.get("onus"):
        return False
    cur_snap = _build_olt_config_snapshot(olt_data)
    cur_json = json.dumps(cur_snap, sort_keys=True, separators=(",", ":"))
    prev_json = database.get_setting("olt_config_snapshot", "").strip()

    if not prev_json:
        database.set_setting("olt_config_snapshot", cur_json)
        return False

    if cur_json == prev_json:
        return False

    if database.get_setting("olt_auto_save", "yes") != "yes":
        database.set_setting("olt_config_snapshot", cur_json)
        return False

    res = save_olt_config_task("Auto-Save: OLT Change Detected")
    if res.get("ok"):
        database.set_setting("olt_config_snapshot", cur_json)
        return True
    return False


def get_block_mode() -> str:
    return database.get_setting("block_mode", "address_list")


def unblock_in_mikrotik(username: str):
    mark_recently_unblocked(username)
    try:
        api = get_mikrotik_conn()
        try:
            api.unblock_user_by_name(username)
        finally:
            api.close()
    except Exception as e:
        logger.error(f"Unblock failed for {username}: {e}")


def block_in_mikrotik(username: str, ip_address: Optional[str] = None):
    try:
        api = get_mikrotik_conn()
        try:
            api.block_customer(username, ip_address=ip_address, mode=get_block_mode())
        finally:
            api.close()
    except Exception as e:
        logger.error(f"Block failed for {username}: {e}")


def enforce_expired_active_users(expired_ips: list):
    try:
        api = get_mikrotik_conn()
        mode = get_block_mode()
        try:
            for uname, ip in expired_ips:
                try:
                    api.block_customer(uname, ip_address=ip, mode=mode)
                except Exception as ue:
                    logger.error(f"Enforce expired failed for {uname}: {ue}")
        finally:
            api.close()
    except Exception as e:
        logger.error(f"Enforce expired failed: {e}")


def save_auto_links_task(links: list):
    for cust_id, pon_id, onu_id, onu_sn in links:
        try:
            database.link_customer_onu(cust_id, pon_id, onu_id, onu_sn)
        except Exception as e:
            logger.error(f"Auto link failed for cust {cust_id}: {e}")


def build_cust_mac_map(customers: list, actives: dict, secrets_list: list) -> dict:
    cust_by_uname = {c["username"].strip().lower(): c for c in customers}
    cust_by_mac = {}
    for c in customers:
        if c.get("mac_address"):
            cust_by_mac[normalize_mac(c["mac_address"])] = c
    for s in secrets_list:
        uname_l = (s.get("name") or "").strip().lower()
        if uname_l not in cust_by_uname:
            continue
        for raw_mac in (s.get("caller_id", ""), s.get("last_caller_id", "")):
            cid = normalize_mac(raw_mac)
            if cid:
                cust_by_mac[cid] = cust_by_uname[uname_l]
    for uname, act in actives.items():
        cid = normalize_mac(act.get("caller_id", ""))
        if cid and uname.strip().lower() in cust_by_uname:
            cust_by_mac[cid] = cust_by_uname[uname.strip().lower()]
    return cust_by_mac


def get_remote_web_host_port():
    olt_url = database.get_setting("olt_url", "").strip()
    if not olt_url:
        return "", None
    parsed = urlparse(olt_url if "://" in olt_url else f"https://{olt_url}")
    return parsed.hostname or "", parsed.port


def get_router_access_state(include_expired: bool = False):
    raw = database.get_setting("router_access_state", "").strip()
    if not raw:
        return None
    try:
        data = json.loads(raw)
        if not isinstance(data, dict) or not data.get("username"):
            return None
        if not include_expired and float(data.get("expires_at") or 0) <= time.time():
            return None
        return data
    except Exception:
        return None


def activate_customer_router_forward(username: str, target_ip: str, target_port: int = 8080, scheme: str = "http", ttl_seconds: int = 600) -> str:
    host, ext_port = get_remote_web_host_port()
    if not host or not ext_port:
        raise ValueError("Settings-এ OLT Web URL (যেমন https://remote1.dslabbd.com:32248) সেট করা নেই!")
    api = get_mikrotik_conn()
    try:
        api.set_customer_router_forward(target_ip, int(target_port))
    finally:
        api.close()
    sch = "https" if (scheme or "").strip().lower() == "https" else "http"
    state = {
        "username": username,
        "ip": target_ip,
        "port": int(target_port),
        "scheme": sch,
        "url": f"{sch}://{host}:{ext_port}",
        "expires_at": time.time() + int(ttl_seconds),
    }
    database.set_setting("router_access_state", json.dumps(state))
    return state["url"]


def restore_olt_forward(force: bool = False) -> bool:
    raw = database.get_setting("router_access_state", "").strip()
    if not raw:
        if not force:
            return False
    elif not force:
        state = get_router_access_state(include_expired=True)
        if state and float(state.get("expires_at") or 0) > time.time():
            return False
    api = get_mikrotik_conn()
    try:
        api.clear_customer_router_forward()
    finally:
        api.close()
    database.set_setting("router_access_state", "")
    return True


class LegacyRouterTLSAdapter(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        ctx.options |= getattr(ssl, "OP_LEGACY_SERVER_CONNECT", 0x4)
        try:
            ctx.minimum_version = ssl.TLSVersion.TLSv1
        except Exception:
            pass
        try:
            ctx.set_ciphers("DEFAULT:@SECLEVEL=0")
        except Exception:
            pass
        kwargs["ssl_context"] = ctx
        return super().init_poolmanager(*args, **kwargs)


def get_router_http_session() -> requests.Session:
    sess = requests.Session()
    sess.verify = False
    sess.mount("https://", LegacyRouterTLSAdapter())
    return sess


def probe_customer_router(direct_url: str, target_ip: str, target_port: int):
    host_hdr = f"{target_ip}:{int(target_port)}" if int(target_port) not in (80, 443) else target_ip
    try:
        with get_router_http_session() as sess:
            resp = sess.get(
                direct_url,
                headers={"Host": host_hdr, "User-Agent": "Mozilla/5.0", "Connection": "close"},
                timeout=(3, 5),
                verify=False,
                allow_redirects=False,
            )
        loc = resp.headers.get("location", "")
        msg = f"HTTP {resp.status_code}" + (f" -> {loc}" if loc else "")
        return True, msg
    except Exception as e:
        return False, str(e)


def switch_customer_router_port(ra_state: dict, new_port: int, new_scheme: str) -> dict:
    host, ext_port = get_remote_web_host_port()
    if not host or not ext_port:
        raise ValueError("Settings-এ OLT Web URL সেট করা নেই!")
    api = get_mikrotik_conn()
    try:
        if not api.update_customer_router_port(int(new_port)):
            api.set_customer_router_forward(ra_state["ip"], int(new_port))
    finally:
        api.close()
    sch = "https" if (new_scheme or "").strip().lower() == "https" else "http"
    updated = dict(ra_state)
    updated["port"] = int(new_port)
    updated["scheme"] = sch
    updated["url"] = f"{sch}://{host}:{ext_port}"
    database.set_setting("router_access_state", json.dumps(updated))
    if updated.get("cust_id"):
        cust = database.get_customer_by_id(updated["cust_id"])
        if cust:
            database.update_customer_router_info(cust["id"], int(new_port), sch, cust.get("router_pass") or "")
    return updated


def auto_connect_customer_router(cust: dict, ttl_seconds: int = 600) -> dict:
    host, ext_port = get_remote_web_host_port()
    if not host or not ext_port:
        raise ValueError("Settings-এ OLT Web URL সেট করা নেই!")

    existing = get_router_access_state()
    uname_l = (cust.get("username") or "").strip().lower()
    if existing and (existing.get("username") or "").strip().lower() == uname_l and (float(existing.get("expires_at") or 0) - time.time() > 60):
        return existing

    api = get_mikrotik_conn()
    found_port = None
    found_scheme = None
    last_err = ""
    try:
        actives = api.get_active_pppoe_simple()
        act = next((v for k, v in actives.items() if k.strip().lower() == uname_l), None)
        if not act or not act.get("address") or act["address"] == "0.0.0.0":
            raise ValueError("গ্রাহক এখন অফলাইন আছেন, তাই রাউটারে ঢোকা যাচ্ছে না!")
        target_ip = act["address"]

        saved_port = int(cust.get("router_port") or 8080)
        saved_scheme = "https" if (cust.get("router_scheme") or "http").strip().lower() == "https" else "http"

        base_candidates = [
            (saved_port, saved_scheme),
            (80, "http"),
            (443, "https"),
            (8080, "http"),
            (8080, "https"),
            (8443, "https"),
            (8888, "http"),
            (8081, "http"),
        ]
        queue = []
        for item in base_candidates:
            if item not in queue:
                queue.append(item)

        rule_id = api.set_customer_router_forward(target_ip, queue[0][0])
        current_nat_port = queue[0][0]
        tried = set()
        first_non_timeout_err = ""

        with get_router_http_session() as http_sess:
            while queue:
                port, scheme = queue.pop(0)
                if (port, scheme) in tried:
                    continue
                tried.add((port, scheme))

                if port != current_nat_port:
                    api.update_customer_router_port(port, rule_id=rule_id)
                    current_nat_port = port

                host_hdr = f"{target_ip}:{port}" if port not in (80, 443) else target_ip
                probe_url = f"{scheme}://{host}:{ext_port}/"
                t_out = (2.5, 3.0) if port in (saved_port, 443, 80, 8080) else (1.8, 2.0)
                try:
                    resp = http_sess.get(
                        probe_url,
                        headers={"Host": host_hdr, "User-Agent": "Mozilla/5.0", "Connection": "close"},
                        timeout=t_out,
                        verify=False,
                        allow_redirects=False,
                    )
                except requests.exceptions.SSLError as e:
                    last_err = str(e)
                    if not first_non_timeout_err:
                        first_non_timeout_err = last_err
                    continue
                except requests.exceptions.RequestException as e:
                    last_err = str(e)
                    if not first_non_timeout_err and "timed out" not in last_err.lower():
                        first_non_timeout_err = last_err
                    if scheme == "http" and (port, "https") not in tried and "RemoteDisconnected" in str(e):
                        queue.insert(0, (port, "https"))
                    continue

                if resp.status_code in (301, 302, 303, 307, 308):
                    loc = (resp.headers.get("location") or "").strip()
                    parsed = urlparse(loc)
                    redir_scheme = (parsed.scheme or scheme).lower()
                    redir_port = parsed.port or (443 if redir_scheme == "https" else (80 if parsed.scheme else port))
                    if (parsed.scheme or parsed.port) and (redir_port != port or redir_scheme != scheme):
                        if (redir_port, redir_scheme) not in tried:
                            queue.insert(0, (redir_port, redir_scheme))
                            continue
                    found_port, found_scheme = port, scheme
                    break

                if resp.status_code == 400 and scheme == "http":
                    if (port, "https") not in tried:
                        queue.insert(0, (port, "https"))
                    continue

                if resp.status_code < 500:
                    found_port, found_scheme = port, scheme
                    break
    finally:
        api.close()

    if not found_port:
        err_detail = first_non_timeout_err or last_err or "No response"
        raise RuntimeError(f"রাউটারের কোনো পোর্টে (80/443/8080/8443/8888) সাড়া পাওয়া যায়নি ({err_detail})। কাস্টমারের রাউটারে Remote Management চালু আছে কি না দেখুন।")

    database.update_customer_router_info(cust["id"], found_port, found_scheme, cust.get("router_pass") or "")
    state = {
        "cust_id": cust["id"],
        "username": cust["username"],
        "ip": target_ip,
        "port": int(found_port),
        "scheme": found_scheme,
        "url": f"{found_scheme}://{host}:{ext_port}",
        "expires_at": time.time() + int(ttl_seconds),
    }
    database.set_setting("router_access_state", json.dumps(state))
    return state


def auto_sync_olt_links_task():
    if not database.get_setting("olt_url", "").strip():
        return {"linked": 0}
    try:
        restore_olt_forward(force=False)
        if get_router_access_state():
            return {"linked": 0, "skipped": "router_access_active"}
        customers = database.get_all_customers()
        actives, secrets_list = {}, []
        try:
            api = get_mikrotik_conn()
            try:
                actives = api.get_active_pppoe_simple()
                secrets_list = api.get_all_secrets()
            finally:
                api.close()
        except Exception:
            pass

        cust_by_mac = build_cust_mac_map(customers, actives, secrets_list)
        cust_by_onu, cust_by_sn = {}, {}
        for c in customers:
            if c.get("olt_pon") and c.get("olt_onuid"):
                cust_by_onu[(int(c["olt_pon"]), int(c["olt_onuid"]))] = c
            if c.get("onu_sn"):
                cust_by_sn[c["onu_sn"].strip().upper()] = c

        olt_data = get_olt_conn().get_onus(pon_id=None)
        links = []
        for o in olt_data.get("onus", []):
            if cust_by_onu.get((o["pon_id"], o["onu_id"])) or cust_by_sn.get((o.get("sn") or "").strip().upper()):
                continue
            matched = []
            seen_ids = set()
            for omac in o.get("macs", []):
                mc = cust_by_mac.get(omac)
                if mc and mc["id"] not in seen_ids:
                    matched.append(mc)
                    seen_ids.add(mc["id"])
            if len(matched) == 1:
                links.append((matched[0]["id"], o["pon_id"], o["onu_id"], o.get("sn") or ""))
        if links:
            save_auto_links_task(links)
        auto_saved = check_olt_changes_and_autosave(olt_data)
        return {"linked": len(links), "auto_saved": auto_saved}
    except Exception as e:
        logger.error(f"auto_sync_olt_links_task error: {e}")
        return {"linked": 0, "error": str(e)}


def sync_secret_to_mikrotik(username, password, profile="default"):
    try:
        api = get_mikrotik_conn()
        api.create_pppoe_secret(username, password, profile=profile, comment="Created from Web Portal")
        api.close()
    except Exception as e:
        logger.error(f"Sync secret failed {username}: {e}")


def delete_secret_from_mikrotik(username):
    try:
        api = get_mikrotik_conn()
        api.delete_pppoe_secret(username)
        api.close()
    except Exception as e:
        logger.error(f"Delete secret failed {username}: {e}")


def check_expired_users_task():
    newly_expired = []
    try:
        newly_expired = database.sync_expired_customers()
    except Exception as e:
        logger.error(f"sync_expired_customers error: {e}")
        return {"expired_marked": 0, "blocked": 0, "error": str(e)}

    try:
        api = get_mikrotik_conn()
        try:
            actives = api.get_active_pppoe_simple()
            all_secrets = api.get_all_secrets()
            skip_disable = {
                (s.get("name") or "").strip().lower()
                for s in all_secrets
                if s.get("disabled") and was_recently_unblocked(s.get("name") or "")
            }
            mk_added, mk_disabled_synced = database.sync_mikrotik_all(all_secrets, skip_disable_lower=skip_disable)

            expired_names = database.get_all_expired_usernames()
            if not expired_names:
                return {"expired_marked": len(newly_expired), "mk_added": mk_added, "mk_disabled_synced": mk_disabled_synced, "blocked": 0}
            mode = get_block_mode()
            expired_lower = {u.strip().lower() for u in expired_names}
            actives_by_lower = {u.strip().lower(): info for u, info in actives.items()}
            to_block_by_lower = {u.strip().lower(): u for u in newly_expired}
            for active_u in actives:
                ul = active_u.strip().lower()
                if ul in expired_lower:
                    to_block_by_lower.setdefault(ul, active_u)
            if mode in ("disable_secret", "both"):
                for s in all_secrets:
                    sname = (s.get("name") or "").strip()
                    sl = sname.lower()
                    if sl in expired_lower and not s.get("disabled"):
                        to_block_by_lower.setdefault(sl, sname)
            blocked = 0
            for ul, uname in to_block_by_lower.items():
                ip = actives_by_lower[ul]["address"] if ul in actives_by_lower else None
                try:
                    api.block_customer(uname, ip_address=ip, mode=mode)
                    blocked += 1
                except Exception as ue:
                    logger.error(f"Block customer failed for {uname}: {ue}")
            return {"expired_marked": len(newly_expired), "mk_added": mk_added, "mk_disabled_synced": mk_disabled_synced, "blocked": blocked, "mode": mode}
        finally:
            api.close()
    except Exception as e:
        logger.error(f"check_expired_users_task MikroTik error: {e}")
        return {"expired_marked": len(newly_expired), "blocked": 0, "mikrotik_error": str(e)}


def parse_mk_dt(dt_str: str):
    s = (dt_str or "").strip()
    if not s or "1970" in s:
        return None
    for fmt in ("%b/%d/%Y %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.datetime.strptime(s, fmt)
        except Exception:
            pass
    try:
        return datetime.datetime.strptime(s.title(), "%b/%d/%Y %H:%M:%S")
    except Exception:
        return None


def format_offline_ago(router_now, last_logout_str: str) -> str:
    dt = parse_mk_dt(last_logout_str)
    if not dt or not router_now:
        return ""
    secs = int((router_now - dt).total_seconds())
    if secs < 0:
        return ""
    if secs < 60:
        return f"{secs} সেকেন্ড আগে"
    mins = secs // 60
    if mins < 60:
        return f"{mins} মিনিট আগে"
    hrs = mins // 60
    rem_mins = mins % 60
    if hrs < 24:
        return f"{hrs} ঘণ্টা {rem_mins} মিনিট আগে" if rem_mins else f"{hrs} ঘণ্টা আগে"
    days = hrs // 24
    rem_hrs = hrs % 24
    return f"{days} দিন {rem_hrs} ঘণ্টা আগে" if rem_hrs else f"{days} দিন আগে"


def calculate_expiry_label(expiry_str: str, status_str: str):
    now = datetime.datetime.now()
    exp_dt = database.parse_expiry_dt(expiry_str)
    if exp_dt is None:
        return "Expired", "bg-danger text-white", "Suspended", "bg-warning-subtle text-warning-emphasis border border-warning-subtle"

    if exp_dt < now:
        diff = now - exp_dt
        days, hours = max(0, diff.days), diff.seconds // 3600
        label = f"Expired {days} দিন" if days > 0 else f"Expired {hours} ঘণ্টা"
        return label, "bg-danger-subtle text-danger border border-danger-subtle", "Expired", "bg-danger-subtle text-danger border border-danger-subtle"

    diff = exp_dt - now
    days, hours = diff.days, diff.seconds // 3600
    rem_label = f"{days} দিন left" if days > 0 else f"{hours} ঘণ্টা left"
    if status_str != "active":
        return f"Off ({rem_label})", "bg-warning-subtle text-warning-emphasis border border-warning-subtle", "Manual Off", "bg-danger text-white"
    return rem_label, "bg-success-subtle text-success border border-success-subtle", "Active", "bg-success-subtle text-success border border-success-subtle"


def pass_hash(pwd: str) -> str:
    return hashlib.sha256(pwd.encode("utf-8")).hexdigest()[:16]


def get_serializer() -> URLSafeSerializer:
    return URLSafeSerializer(database.get_setting("session_secret", "isp-default-secret-key"), salt="admin-auth")


def is_authenticated(request: Request) -> bool:
    cookie_val = request.cookies.get(COOKIE_NAME)
    if not cookie_val:
        return False
    admin_pass = database.get_setting("admin_password", "admin123")
    try:
        data = get_serializer().loads(cookie_val)
        return data.get("auth") is True and data.get("ph") == pass_hash(admin_pass)
    except BadSignature:
        return False


def admin_navbar(active_tab: str = "dashboard") -> str:
    company = h(get_company_name())
    def cls(t): return "btn btn-primary fw-bold" if active_tab == t else "btn btn-outline-secondary fw-bold"
    return f"""
    <div class="d-flex flex-wrap justify-content-between align-items-center mb-4 pb-3 border-bottom gap-2 bg-white p-3 rounded-3 shadow-sm">
        <div><h4 class="fw-bold mb-0"><i class="fa-solid fa-satellite-dish text-primary me-2"></i>{company}</h4></div>
        <div class="d-flex flex-wrap gap-2 align-items-center">
            <a href="/admin" class="{cls('dashboard')} btn-sm"><i class="fa-solid fa-users me-1"></i> গ্রাহক তালিকা</a>
            <a href="/admin/payments" class="{cls('payments')} btn-sm"><i class="fa-solid fa-receipt me-1"></i> পেমেন্ট হিস্ট্রি</a>
            <a href="/admin/olt" class="{cls('olt')} btn-sm"><i class="fa-solid fa-diagram-project me-1"></i> OLT মনিটর</a>
            <a href="/admin/settings" class="{cls('settings')} btn-sm"><i class="fa-solid fa-gear me-1"></i> Settings</a>
            <a href="/" target="_blank" class="btn btn-outline-info btn-sm fw-bold"><i class="fa-solid fa-arrow-up-right-from-square me-1"></i> পোর্টাল</a>
            <a href="/logout" class="btn btn-outline-danger btn-sm" title="লগআউট"><i class="fa-solid fa-power-off"></i></a>
        </div>
    </div>"""
