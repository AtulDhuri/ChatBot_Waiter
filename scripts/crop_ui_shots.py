"""Crop the staff/guest panels out of the latest demo recordings into demo-recording/new-ui/."""
from pathlib import Path
from PIL import Image

D = Path(__file__).resolve().parent.parent / "demo-recording"
OUT = D / "new-ui"
OUT.mkdir(exist_ok=True)

CROPS = {
    "guest-06-order-placed.png": ("e2e-01-guest-order.png", (520, 92, 920, 984)),
    "guest-07-pay-qr.png": ("e2e-03-upi-qr.png", (520, 92, 920, 984)),
    "guest-08-live-tracking.png": ("full-08-cappuccino-preparing.png", (36, 122, 392, 880)),
    "kitchen-board.png": ("full-08-cappuccino-preparing.png", (430, 106, 946, 360)),
    "manager-dashboard.png": ("full-08-cappuccino-preparing.png", (967, 106, 1579, 884)),
    "reports-overview.png": ("full-20-reports-overview.png", (0, 64, 1600, 900)),
}

for out, (src, box) in CROPS.items():
    Image.open(D / src).crop(box).save(OUT / out)
    print("saved", out)

