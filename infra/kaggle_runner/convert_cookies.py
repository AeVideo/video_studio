import json

SRC = "/home/oasis/.kaggle_session/cookies_raw.json"
DST = "/home/oasis/.kaggle_session/cookies_playwright.json"

SAME_SITE_MAP = {
    "no_restriction": "None",
    "unspecified": "Lax",
    "lax": "Lax",
    "strict": "Strict",
    "none": "None",
}

with open(SRC) as f:
    raw = json.load(f)

out = []
for c in raw:
    item = {
        "name": c["name"],
        "value": c["value"],
        "domain": c["domain"],
        "path": c.get("path", "/"),
        "httpOnly": c.get("httpOnly", False),
        "secure": c.get("secure", True),
        "sameSite": SAME_SITE_MAP.get(str(c.get("sameSite", "lax")).lower(), "Lax"),
    }
    exp = c.get("expirationDate")
    item["expires"] = int(exp) if exp else -1
    out.append(item)

with open(DST, "w") as f:
    json.dump(out, f, indent=2)

print(f"Сконвертировано кук: {len(out)} -> {DST}")
