"""对照夸克官方 PC 扫码页 bundle 实测：client_id=386 + POST 表单。"""
import time
import urllib.parse

import httpx

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36"
H = {
    "User-Agent": UA,
    "Content-Type": "application/x-www-form-urlencoded",
    "Referer": "https://pan.quark.cn/",
    "Origin": "https://pan.quark.cn",
}

with httpx.Client(timeout=15, headers=H) as c:
    body = {"client_id": "386", "v": "1.2", "request_id": str(int(time.time() * 1000))}
    r = c.post("https://uop.quark.cn/cas/ajax/getTokenForQrcodeLogin", content=urllib.parse.urlencode(body))
    print("token:", r.status_code, r.text[:300])
    tok = r.json()["data"]["members"]["token"]
    biz = "S:custom|OPT:SAREA@0|OPT:IMMERSIVE@1|OPT:BACK_BTN_STYLE@0"
    qr = ("https://su.quark.cn/4_eMHBJ?uc_param_str=&token=" + tok + "&client_id=386&uc_biz_str="
          + urllib.parse.quote(biz, safe=""))
    print("QR URL:", qr)
    for i in range(4):
        body = {"client_id": "386", "v": "1.2", "request_id": str(int(time.time() * 1000)), "token": tok}
        r = c.post("https://uop.quark.cn/cas/ajax/getServiceTicketByQrcodeToken", content=urllib.parse.urlencode(body))
        print("poll %ds:" % (i * 2), r.status_code, r.text[:300])
        time.sleep(2)
