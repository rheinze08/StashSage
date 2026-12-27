# Price items with the desktop app

Choose your league in **Home** and leave StashSage running. In **Help → Setups**,
turn on **Allow phones and agents to connect** and use **Copy access token**
(or enable the local API in **Home → Settings → API**, where **Sold!** and
**Item pricing** can be toggled independently). The token (`stash_watch_api_token`)
also grants access to your **Sold!** records when the **Sold!** door is enabled.
Keep it private. No hosted API key is needed.

Use the default base URL `http://127.0.0.1:5006` or the port you selected in
**Advanced settings** (`stash_watch_api_port`). The listener is local to this
PC. If you already share it through Tailscale Serve, that connection also
provides access to predictions. Turning off the switch stops both APIs.

For example, with the token in `STASHSAGE_TOKEN`, send a rare item's copied text
using Python and Requests.

```python
import os
import requests

response = requests.post(
    "http://127.0.0.1:5006/predict",
    headers={"Authorization": f"Bearer {os.environ['STASHSAGE_TOKEN']}"},
    json={"item_text": "Item Class: Rings\nRarity: Rare\nDoom Band\nRuby Ring\n--------\n+30 to maximum Life"},
    timeout=60,
)
data = response.json()
if response.ok:
    print(data["league"]["label"], data["xgb"]["predictions"]["xgb"], "exalts")
else:
    print(data["error"]["code"], data["error"]["message"])
```

Both `POST /predict` and `POST /predict-gui` accept the hosted request format
and either a Bearer token or `X-API-Key`. Omit `league` to use the current
selection. An explicit ID, label or trade league name must match it. A request
never switches the desktop's league.

The result includes `target_item`, `currency_conversions`, `xgb_visual` and
`knn.neighbors`. A different league returns `400 invalid_league`. If there is
no usable active set, expect `503 league_unavailable`. A missing model for the
item returns `404 no_model`.
