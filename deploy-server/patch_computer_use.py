"""一次性脚本：把 AstrBot 的 Computer Use 切换到 Shipyard Neo 沙箱。

在容器内执行：python3 - < 本文件
"""
import json
import shutil

PATH = "/AstrBot/data/cmd_config.json"

with open(PATH, encoding="utf-8-sig") as f:
    cfg = json.load(f)

shutil.copy(PATH, PATH + ".bak")

ps = cfg.setdefault("provider_settings", {})
ps["computer_use_runtime"] = "sandbox"
ps["computer_use_require_admin"] = True

sb = ps.setdefault("sandbox", {})
sb["booter"] = "shipyard_neo"
sb["shipyard_neo_endpoint"] = "http://10.0.0.6:8114"
sb["shipyard_neo_access_token"] = ""
sb["shipyard_neo_profile"] = "python-default"
sb["shipyard_neo_ttl"] = 3600

admins = cfg.get("admins_id") or []
if isinstance(admins, str):
    admins = [admins]
for qq in ("1361371152", "1733064202"):
    if qq not in admins:
        admins.append(qq)
cfg["admins_id"] = admins

with open(PATH, "w", encoding="utf-8") as f:
    json.dump(cfg, f, ensure_ascii=False, indent=2)

print("runtime =", ps["computer_use_runtime"])
print("booter =", sb["booter"])
print("endpoint =", sb["shipyard_neo_endpoint"])
print("token_len =", len(sb["shipyard_neo_access_token"]))
print("admins_id =", cfg["admins_id"])
