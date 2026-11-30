"""
Standalone CLI test — runs a fal.ai image-to-3D job without the Qt UI.
Usage:
    python test_generation.py                          # uses defaults
    python test_generation.py --model tripo --image 3  # pick model + test image
    python test_generation.py --url https://...        # custom image URL

Models shorthand: hunyuan | tripo | meshy | trellis | rodin | sam | pixal
"""
import argparse
import sys
import os
from pathlib import Path

# load .env
_env = Path(__file__).parent / ".env"
if _env.exists():
    for line in _env.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())

# ── test image catalogue ──────────────────────────────────────────────────────

TEST_IMAGES = [
    ("Sneaker",           "https://images.unsplash.com/photo-1542291026-7eec264c27ff?w=800&q=80"),
    ("Wooden Chair",      "https://images.unsplash.com/photo-1555041469-a586c61ea9bc?w=800&q=80"),
    ("Red Apple",         "https://images.unsplash.com/photo-1568702846914-96b305d2aaeb?w=800&q=80"),
    ("Backpack",          "https://images.unsplash.com/photo-1553062407-98eeb64c6a62?w=800&q=80"),
    ("Vintage Camera",    "https://images.unsplash.com/photo-1526170375885-4d8ecf77b99f?w=800&q=80"),
    ("Motorcycle Helmet", "https://images.unsplash.com/photo-1558618666-fcd25c85cd64?w=800&q=80"),
    ("Coffee Mug",        "https://images.unsplash.com/photo-1514228742587-6b1558fcca3d?w=800&q=80"),
    ("Toy Robot",         "https://storage.googleapis.com/falserverless/model_tests/tripo/toy_robot.webp"),
    ("Corgi Dog",         "https://storage.googleapis.com/falserverless/model_tests/tripo/corgi.webp"),
    ("Astronaut",         "https://storage.googleapis.com/falserverless/model_tests/hunyuan3d/astronaut.webp"),
]

MODEL_SHORTCUTS = {
    "hunyuan": "fal-ai/hunyuan3d-v3/image-to-3d",
    "tripo":   "fal-ai/tripo3d/h3.1/image-to-3d",
    "meshy":   "fal-ai/meshy/v6/image-to-3d",
    "trellis": "fal-ai/trellis-2",
    "rodin":   "fal-ai/hyper3d/rodin/v2.5",
    "sam":     "fal-ai/sam-3/3d-objects",
    "pixal":   "fal-ai/pixal3d",
}


def run(model_id: str, image_url: str, extra: dict):
    try:
        import fal_client
    except ImportError:
        print("ERROR: fal-client not installed. Run: python -m pip install fal-client")
        sys.exit(1)

    if not os.environ.get("FAL_KEY"):
        print("ERROR: FAL_KEY not set. Add it to .env or set it as an env variable.")
        sys.exit(1)

    print(f"\n{'─'*60}")
    print(f"  Model : {model_id}")
    print(f"  Image : {image_url}")
    if extra:
        print(f"  Params: {extra}")
    print(f"{'─'*60}\n")

    def on_update(update):
        for log in getattr(update, "logs", []) or []:
            msg = log.get("message", "")
            if msg:
                print(f"  [log] {msg}")

    print("Submitting job…")
    result = fal_client.subscribe(
        model_id,
        arguments={"image_url": image_url, **extra},
        with_logs=True,
        on_queue_update=on_update,
    )

    # extract URL
    model_url = ""
    for key in ("model_mesh", "mesh", "model"):
        obj = result.get(key)
        if isinstance(obj, dict) and obj.get("url"):
            model_url = obj["url"]
            break
    if not model_url:
        model_url = result.get("model_url") or result.get("glb_url") or result.get("url") or ""

    print(f"\n{'─'*60}")
    print(f"  DONE  : {model_url or '(no URL found in result)'}")
    print(f"  Keys  : {list(result.keys())}")
    print(f"{'─'*60}\n")

    if model_url:
        # open in browser
        import webbrowser, tempfile
        html = f"""<!DOCTYPE html><html><head>
<script type="module" src="https://ajax.googleapis.com/ajax/libs/model-viewer/3.5.0/model-viewer.min.js"></script>
</head><body style="margin:0;background:#0d1017;">
<model-viewer src="{model_url}" auto-rotate camera-controls style="width:100vw;height:100vh;"></model-viewer>
</body></html>"""
        f = tempfile.NamedTemporaryFile(suffix=".html", delete=False, mode="w")
        f.write(html)
        f.close()
        print(f"Opening 3D viewer in browser: {f.name}")
        webbrowser.open(f"file://{f.name}")

    return model_url


def main():
    parser = argparse.ArgumentParser(description="Test fal.ai image-to-3D generation")
    parser.add_argument("--model",  default="tripo",
                        help="Model shorthand: hunyuan|tripo|meshy|trellis|rodin|sam|pixal  (default: tripo)")
    parser.add_argument("--image",  type=int, default=7,
                        help=f"Test image index 0-{len(TEST_IMAGES)-1} (default: 7 = Toy Robot)")
    parser.add_argument("--url",    default="",
                        help="Override with a custom image URL")
    parser.add_argument("--list",   action="store_true",
                        help="List available test images and models")
    args = parser.parse_args()

    if args.list:
        print("\nTest images:")
        for i, (name, url) in enumerate(TEST_IMAGES):
            print(f"  [{i:2d}] {name:<25} {url[:60]}…")
        print("\nModel shortcuts:")
        for k, v in MODEL_SHORTCUTS.items():
            print(f"  {k:<10} → {v}")
        return

    model_id  = MODEL_SHORTCUTS.get(args.model, args.model)
    image_url = args.url or TEST_IMAGES[min(args.image, len(TEST_IMAGES)-1)][1]

    run(model_id, image_url, {})


if __name__ == "__main__":
    main()
