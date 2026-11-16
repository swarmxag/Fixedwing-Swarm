
import os
import logging
from io import BytesIO
from pathlib import Path

import requests
from flask import Flask, jsonify, send_file

app = Flask(__name__)

# Change this to your Jetson's actual IP address
JETSON_BASE_URL = os.getenv(
    "JETSON_BASE_URL",
    "http://192.168.2.122:8000"
)

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png"}

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("JetsonImageClient")


# 1. Check Jetson connectivity
@app.route("/api/jetson/health", methods=["GET"])
def jetson_health():
    try:
        response = requests.get(
            f"{JETSON_BASE_URL}/health",
            timeout=5
        )
        response.raise_for_status()

        return jsonify({
            "success": True,
            "jetson": response.json()
        })

    except requests.RequestException as e:
        logger.exception("Jetson connection failed")
        return jsonify({
            "success": False,
            "message": str(e)
        }), 502


# 2. Get available image filenames from Jetson
@app.route("/api/jetson/images", methods=["GET"])
def get_jetson_images():
    try:
        response = requests.get(
            f"{JETSON_BASE_URL}/get_image_list",
            timeout=10
        )
        response.raise_for_status()

        data = response.json()

        if not data.get("success"):
            return jsonify(data), 502

        return jsonify({
            "success": True,
            "count": data.get("count", 0),
            "images": data.get("result", [])
        })

    except requests.RequestException as e:
        logger.exception("Failed to get image list")
        return jsonify({
            "success": False,
            "message": str(e)
        }), 502


# 3. Download a selected image from Jetson
@app.route("/api/jetson/images/<filename>", methods=["GET"])
def download_jetson_image(filename):
    try:
        # Validate filename
        if (
            not filename
            or filename != Path(filename).name
            or filename in {".", ".."}
            or Path(filename).suffix.lower() not in IMAGE_EXTENSIONS
        ):
            return jsonify({
                "success": False,
                "message": "Invalid filename"
            }), 400

        logger.info("Requesting image from Jetson: %s", filename)

        response = requests.get(
            f"{JETSON_BASE_URL}/get_image/{filename}",
            timeout=(5, 30),
            stream=True
        )

        if response.status_code == 404:
            response.close()
            return jsonify({
                "success": False,
                "message": "Image not found on Jetson"
            }), 404

        response.raise_for_status()

        # Read received image
        image_data = response.content
        response.close()

        if not image_data:
            return jsonify({
                "success": False,
                "message": "Received empty image"
            }), 502

        content_type = response.headers.get(
            "Content-Type", "application/octet-stream"
        )

        logger.info(
            "Image received successfully: %s (%d bytes)",
            filename,
            len(image_data)
        )

        return send_file(
            BytesIO(image_data),
            mimetype=content_type,
            as_attachment=False,
            download_name=filename
        )

    except requests.RequestException as e:
        logger.exception("Image transfer failed")
        return jsonify({
            "success": False,
            "message": str(e)
        }), 502

    except Exception as e:
        logger.exception("Unexpected image error")
        return jsonify({
            "success": False,
            "message": str(e)
        }), 500


if __name__ == "__main__":
    print("Starting Ground Image Receiver...")
    print("Jetson URL:", JETSON_BASE_URL)

    app.run(
        host="0.0.0.0",
        port=6000,
        debug=False,
        threaded=True
    )
