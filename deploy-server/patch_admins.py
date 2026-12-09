"""一次性脚本：收紧管理员名单，只保留站长本人。

172.3064202 由审批白名单控制（可直接执行），不需要额外的管理员权限。
"""
import json
import shutil

PATH = "/AstrBot/data/cmd_config.json"

with open(PATH, encoding="utf-8-sig") as f:
    cfg = json.load(f)

shutil.copy(PATH, PATH + ".bak2")

admins = cfg.get("admins_id") or []
if isinstance(admins, str):
    admins = [admins]
admins = [a for a in admins if str(a) != "1733064202"]
cfg["admins_id"] = admins

with open(PATH, "w", encoding="utf-8") as f:
    json.dump(cfg, f, ensure_ascii=False, indent=2)

print("admins_id =", cfg["admins_id"])
