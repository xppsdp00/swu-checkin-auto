# -*- coding: utf-8 -*-
"""只读探针：在 GitHub runner 上逐步复现打卡流程，打印每一步的真实结果。

不提交任何签到 —— 只做读操作，用来定位 [4] 到底出在哪一步。
用法：Actions → 诊断探针 → Run workflow（或 API 触发）
"""
import json
import os
import sys
import time
import traceback

import requests

from swu_checkin.check_in import _parse_dormitory_data
from swu_checkin.get_info import (
    CAS_CALLBACK_URL,
    CAS_LOGIN_ENTRY_URL,
    IDM_BASE_URL,
    IDM_VALIDATE_CODE_URL,
    OAUTH_GOTO_BASE64,
    TOKEN_EXCHANGE_URL,
    USER_INFO_URL,
    build_idm_login_url,
    build_login_form_data,
    extract_state_from_url,
    extract_ticket_from_url,
    get_dormitory,
    get_student_id,
    get_token,
    get_transition_today,
    parse_code_random,
    recognize_captcha,
    transform_ticket,
)
from swu_checkin.des import des
from swu_checkin.identity import submit_identity_selection_if_needed

TIMEOUT = 15
u = os.environ["SWUDK_USERNAME"]
p = os.environ["SWUDK_PASSWORD"]

VERIFY_URL = "https://of.swu.edu.cn/gateway/fighter-baida/api/cqlc/verify"
VERIFY_BUSINESS_KEY = "d7402bfaebf411f1b5760242ac130002"


def verify_location(token: str, address: str, latitude: float, longitude: float) -> None:
    """只读校验：这组坐标是否落在签到范围内（不提交签到）。"""
    map_data = {
        "errorCode": 0,
        "errorMessage": "",
        "locationType": 5,
        "accuracy": 30,
        "latitude": latitude,
        "longitude": longitude,
        "province": "",
        "city": "",
        "district": "",
        "road": "",
        "address": address,
        "netType": "wifi",
        "operatorType": "unknown",
        "imei": "imei",
        "time": int(time.time() * 1000),
        "provider": "lbs",
        "isFromMock": False,
        "isGpsEnabled": True,
        "isWifiEnabled": True,
        "isMobileEnabled": True,
        "isOffset": True,
        "cityAdCode": "023",
        "districtAdCode": "500109",
    }
    response = requests.post(
        VERIFY_URL,
        params={"businessKey": VERIFY_BUSINESS_KEY},
        headers={
            "fighter-auth-token": token,
            "Content-Type": "application/json;charset=UTF-8",
        },
        json={"mapData": map_data},
        timeout=TIMEOUT,
    )
    print(f"  verify: HTTP {response.status_code} {response.text[:500]}", flush=True)


def bj() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() + 8 * 3600))


def step(name, fn):
    print(f"\n=== {name} ===", flush=True)
    t0 = time.time()
    try:
        r = fn()
        print(f"  OK ({time.time() - t0:.1f}s)", flush=True)
        return r
    except Exception:
        print(f"  ✗ 异常 ({time.time() - t0:.1f}s)", flush=True)
        traceback.print_exc()
        return None


print("=" * 60)
print(f"runner UTC  : {time.strftime('%Y-%m-%d %H:%M:%S')}")
print(f"北京时间    : {bj()}")
print(f"python      : {sys.version.split()[0]}")
print(f"出口 IP     : {step('出口 IP', lambda: requests.get('https://api.ipify.org', timeout=TIMEOUT).text)}")
print("=" * 60)

def brief(text: str, n: int = 400) -> str:
    return " ".join(str(text).split())[:n]


def trace_login(username: str, password: str) -> str:
    """逐步复现 get_token，每一步都打印 HTTP 状态和结果摘要（不打印凭证/token）。"""
    session = requests.Session()

    def show(tag, resp):
        for i, h in enumerate(resp.history):
            loc = h.headers.get("Location")
            print(
                f"  [{tag}] hop{i} HTTP {h.status_code} -> {brief(loc, 220) if loc else brief(h.url, 180)}",
                flush=True,
            )
        print(
            f"  [{tag}] HTTP {resp.status_code} len={len(resp.content)} url={brief(resp.url, 160)}",
            flush=True,
        )
        loc = resp.headers.get("Location")
        if loc:
            print(f"  [{tag}] Location: {brief(loc, 200)}", flush=True)
        print(f"  [{tag}] body: {brief(resp.text, 300)}", flush=True)

    resp = session.get(CAS_LOGIN_ENTRY_URL, timeout=TIMEOUT)
    show("1 CAS", resp)
    state = extract_state_from_url(resp.url)
    print(f"  state: {state}", flush=True)
    if not state:
        return ""

    resp = session.get(build_idm_login_url(state), timeout=TIMEOUT)
    show("2 IDM", resp)
    code_random = parse_code_random(resp.text)
    print(f"  codeRandom: {code_random}", flush=True)
    if not code_random:
        return ""

    enc_user, enc_pass = des(username, password, code_random)
    print(f"  DES encrypted: user_len={len(enc_user)} pass_len={len(enc_pass)}", flush=True)

    try:
        captcha_resp = session.get(IDM_VALIDATE_CODE_URL, timeout=TIMEOUT)
        print(
            f"  [4 captcha] HTTP {captcha_resp.status_code} len={len(captcha_resp.content)} "
            f"ctype={captcha_resp.headers.get('Content-Type')}",
            flush=True,
        )
    except Exception:
        traceback.print_exc()
    captcha = recognize_captcha(session, TIMEOUT)
    print(f"  captcha OCR: {captcha!r}", flush=True)

    form_data = build_login_form_data(enc_user, enc_pass, captcha)
    resp = session.post(f"{IDM_BASE_URL}/UI/Login", data=form_data, timeout=TIMEOUT)
    show("5 POST login", resp)
    print(f"  cookies: {[c.name for c in session.cookies]}", flush=True)

    resp = submit_identity_selection_if_needed(
        session,
        resp,
        login_url=f"{IDM_BASE_URL}/UI/Login",
        goto_value=OAUTH_GOTO_BASE64,
        timeout=TIMEOUT,
    )
    show("6 identity", resp)

    # 尝试 A：自动重定向链最终 URL 里的 ticket 直接换 token
    final_ticket = extract_ticket_from_url(resp.url)
    if final_ticket:
        print("  --- 尝试 A：直接用最终 URL 的 ticket 换 token ---", flush=True)
        r2 = session.get(f"{TOKEN_EXCHANGE_URL}?token={final_ticket}&remember=true", timeout=TIMEOUT)
        show("A exchange", r2)
        try:
            body = r2.json()
            if isinstance(body, dict) and body.get("data"):
                print(f"  A token: yes len={len(str(body['data']))}", flush=True)
                return str(body["data"])
        except Exception:
            traceback.print_exc()

    ticket_st = None
    for hop in reversed(resp.history):
        if "callbackAuthorize" in hop.url and "ticket=" in hop.url:
            ticket_st = extract_ticket_from_url(hop.url)
            print(f"  ticket from history [{hop.status_code} {brief(hop.url, 120)}]", flush=True)
            break
    if not ticket_st:
        ticket_st = extract_ticket_from_url(resp.url)
        print("  ticket from final url", flush=True)
    print(f"  ticket: {'yes len=%d' % len(ticket_st) if ticket_st else 'NO'}", flush=True)
    if not ticket_st:
        return ""

    ticket_cd = transform_ticket(ticket_st)
    resp = session.get(f"{CAS_CALLBACK_URL}?code={ticket_cd}@@hxbeat&state={state}", timeout=TIMEOUT)
    show("8a callback", resp)
    print(f"  [8a callback] full body: {brief(resp.text, 2500)}", flush=True)

    token_st = extract_ticket_from_url(resp.url)
    print(f"  token ticket: {'yes len=%d' % len(token_st) if token_st else 'NO'}", flush=True)
    if not token_st:
        return ""

    resp = session.get(f"{TOKEN_EXCHANGE_URL}?token={token_st}&remember=true", timeout=TIMEOUT)
    show("8c exchange", resp)
    try:
        body = resp.json()
        print(f"  exchange keys: {list(body) if isinstance(body, dict) else type(body).__name__}", flush=True)
        data = body.get("data") if isinstance(body, dict) else None
        return data if isinstance(data, str) else ""
    except Exception:
        traceback.print_exc()
        return ""


token = step("1. get_token（登录）", lambda: get_token(u, p, TIMEOUT))
print(f"  token: {'<非空 len=%d>' % len(token) if token else '<空!> 登录失败>'}", flush=True)
if not token:
    print("\n=== 逐步登录 trace ===", flush=True)
    tok2 = step("trace_login", lambda: trace_login(u, p))
    print(f"  trace token: {'yes' if tok2 else 'no'}", flush=True)
    sys.exit("登录失败，探针到此结束")

tr = step("2. get_transition_today（今日任务）", lambda: get_transition_today(token, TIMEOUT))
print(f"  transition: {json.dumps(tr, ensure_ascii=False) if tr else tr}", flush=True)

if tr:
    print("\n  --- 直接裸请求一次，看 HTTP 层 ---", flush=True)
    try:
        raw = requests.post(
            "https://of.swu.edu.cn//gateway/fighter-baida/api/cqtj/getTransitionByToday",
            headers={"fighter-auth-token": token},
            data={"pageNum": 1, "pageSize": 1},
            timeout=TIMEOUT,
        )
        print(f"  HTTP {raw.status_code}  body={raw.text[:300]}", flush=True)
    except Exception:
        traceback.print_exc()

dorm = step("3. get_dormitory（宿舍信息）", lambda: get_dormitory(token, TIMEOUT))
columns = (dorm or {}).get("data", {}).get("columnList", [])
print(f"  columnList: {json.dumps(columns, ensure_ascii=False)[:600]}", flush=True)

# 用生产代码解析一遍，验证缺坐标时的回退是否生效（不提交签到）
try:
    location, building, room = _parse_dormitory_data(columns)
    print(f"  解析结果: location={location} building={building} room={room}", flush=True)
    verify_location(token, building, location["latitude"], location["longitude"])
except Exception:
    traceback.print_exc()

sid = step("4. get_student_id", lambda: get_student_id(token, TIMEOUT))
print(f"  student_id: {'<非空 len=%d>' % len(sid) if sid else sid}", flush=True)

print("\n" + "=" * 60)
print("探针结束 —— 以上每一步都 OK 的话，问题就在最后那个 POST")
print("=" * 60)
