import os
import secrets
import uuid
from datetime import datetime, timezone
from io import BytesIO

import cloudinary
import cloudinary.api
import cloudinary.uploader
from cloudinary.exceptions import NotFound
from werkzeug.exceptions import HTTPException
import qrcode
from PIL import Image, UnidentifiedImageError
from qrcode.image.svg import SvgPathImage
from flask import (
    Blueprint, abort, current_app, flash, redirect, render_template,
    request, session, url_for, Response
)

guest_memories = Blueprint("guest_memories", __name__)

MAX_GUEST_PHOTO_BYTES = 10 * 1024 * 1024
CLOUDINARY_FOLDER = "wedding_guest_memories"

ALLOWED_FORMATS = {
    "JPEG": ".jpg",
    "PNG": ".png",
    "WEBP": ".webp",
    "GIF": ".gif"
}


def configure_cloudinary():
    cloud_name = os.environ.get("CLOUDINARY_CLOUD_NAME")
    api_key = os.environ.get("CLOUDINARY_API_KEY")
    api_secret = os.environ.get("CLOUDINARY_API_SECRET")

    if not all((cloud_name, api_key, api_secret)):
        raise RuntimeError(
            "Cloudinary credentials are not configured."
        )

    cloudinary.config(
        cloud_name=cloud_name,
        api_key=api_key,
        api_secret=api_secret,
        secure=True
    )


def guest_csrf_token():
    token = session.get("guest_memories_csrf")

    if not token:
        token = secrets.token_urlsafe(32)
        session["guest_memories_csrf"] = token

    return token


def check_guest_csrf():
    supplied = request.form.get("csrf_token", "")
    expected = session.get("guest_memories_csrf", "")

    if not expected or not secrets.compare_digest(
        supplied, expected
    ):
        abort(
            400,
            description="Form expired. Please reload and try again."
        )


def require_admin():
    if session.get("admin_logged_in") is not True:
        abort(403)


def load_guest_records():
    configure_cloudinary()

    records = []
    next_cursor = None

    while True:
        options = {
            "type": "upload",
            "prefix": CLOUDINARY_FOLDER + "/",
            "max_results": 500,
            "context": True
        }

        if next_cursor:
            options["next_cursor"] = next_cursor

        result = cloudinary.api.resources(**options)

        for resource in result.get("resources", []):
            public_id = resource.get("public_id", "")
            photo_id = public_id.rsplit("/", 1)[-1]

            if not photo_id or not photo_id.isalnum():
                continue

            context = resource.get("context") or {}
            custom = context.get("custom") or {}

            records.append({
                "id": photo_id,
                "name": custom.get("guest_name", "Wedding Guest"),
                "created_at": custom.get(
                    "created_at",
                    resource.get("created_at", "")
                ),
                "filename": public_id,
                "url": resource.get("secure_url", ""),
                "approved": str(custom.get("approved", "")).lower() == "true"
            })

        next_cursor = result.get("next_cursor")

        if not next_cursor:
            break

    return sorted(
        records,
        key=lambda item: item.get("created_at", ""),
        reverse=True
    )


def load_approved_guest_records():
    return [
        record for record in load_guest_records()
        if record.get("approved") is True
    ]


def upload_guest_photo(raw_data, guest_name, image_format, photo_id):
    configure_cloudinary()

    created_at = datetime.now(timezone.utc).isoformat()
    public_id = f"{CLOUDINARY_FOLDER}/{photo_id}"

    result = cloudinary.uploader.upload(
        BytesIO(raw_data),
        resource_type="image",
        public_id=public_id,
        overwrite=False,
        unique_filename=False,
        context={
            "guest_name": guest_name,
            "created_at": created_at,
            "approved": "false"
        }
    )

    return {
        "id": photo_id,
        "name": guest_name,
        "created_at": created_at,
        "filename": result["public_id"],
        "url": result["secure_url"]
    }


@guest_memories.route("/memories")
def gallery():
    try:
        records = load_guest_records()
    except Exception:
        current_app.logger.exception(
            "Could not retrieve wedding guest memories."
        )
        abort(503, description="Guest gallery is temporarily unavailable.")

    return render_template(
        "memories.html",
        memories=[
            record for record in records
            if record.get("approved") is True
        ],
        csrf_token=guest_csrf_token()
    )


@guest_memories.route("/memories/upload", methods=["POST"])
def upload():
    check_guest_csrf()

    guest_name = " ".join(
        request.form.get("guest_name", "").split()
    ).strip()

    photo = request.files.get("photo")

    if not guest_name or len(guest_name) > 60:
        flash(
            "Please enter your name (up to 60 characters).",
            "error"
        )
        return redirect(url_for("guest_memories.gallery"))

    if not photo or not photo.filename:
        flash("Please choose a photo first.", "error")
        return redirect(url_for("guest_memories.gallery"))

    raw_data = photo.stream.read(MAX_GUEST_PHOTO_BYTES + 1)

    if not raw_data or len(raw_data) > MAX_GUEST_PHOTO_BYTES:
        flash(
            "Please upload a photo no larger than 10 MB.",
            "error"
        )
        return redirect(url_for("guest_memories.gallery"))

    try:
        image = Image.open(BytesIO(raw_data))
        image.verify()

        image = Image.open(BytesIO(raw_data))
        image_format = image.format

        if image_format not in ALLOWED_FORMATS:
            raise ValueError("Unsupported image format.")

    except (
        UnidentifiedImageError,
        OSError,
        ValueError
    ):
        flash(
            "Invalid image. Please use JPG, PNG, WEBP or GIF.",
            "error"
        )
        return redirect(url_for("guest_memories.gallery"))

    photo_id = uuid.uuid4().hex

    try:
        upload_guest_photo(
            raw_data,
            guest_name,
            image_format,
            photo_id
        )

    except Exception:
        current_app.logger.exception(
            "Cloudinary guest photo upload failed."
        )
        flash(
            "Upload failed. Please try again.",
            "error"
        )
        return redirect(url_for("guest_memories.gallery"))

    flash(
        "Your photo was submitted and is awaiting approval.",
        "success"
    )

    return redirect(url_for("guest_memories.gallery"))


@guest_memories.route("/memories/photo/<photo_id>")
def photo(photo_id):
    if not photo_id.isalnum():
        abort(404)

    try:
        configure_cloudinary()

        result = cloudinary.api.resource(
            f"{CLOUDINARY_FOLDER}/{photo_id}",
            resource_type="image",
            context=True
        )

        context = result.get("context") or {}
        custom = context.get("custom") or {}
        approved = str(custom.get("approved", "")).lower() == "true"

        # Pending photos are visible only to an authenticated admin.
        if not approved and session.get("admin_logged_in") is not True:
            abort(404)

        secure_url = result.get("secure_url")

        if not secure_url:
            abort(404)

        return redirect(secure_url)

    except NotFound:
        abort(404)

    except HTTPException:
        raise

    except Exception:
        current_app.logger.exception(
            "Could not retrieve wedding guest photo."
        )
        abort(503)


@guest_memories.route("/memories/qr.svg")
def qr_svg():
    public_base_url = os.environ.get(
        "PUBLIC_BASE_URL", ""
    ).rstrip("/")

    if public_base_url:
        destination = (
            public_base_url
            + url_for("guest_memories.gallery")
        )
    else:
        destination = url_for(
            "guest_memories.gallery",
            _external=True
        )

    qr = qrcode.QRCode(box_size=10, border=4)
    qr.add_data(destination)
    qr.make(fit=True)

    qr_image = qr.make_image(image_factory=SvgPathImage)

    output = BytesIO()
    qr_image.save(output)

    return Response(
        output.getvalue(),
        mimetype="image/svg+xml",
        headers={"Cache-Control": "public, max-age=3600"}
    )


@guest_memories.route("/memories/print")
def print_poster():
    return render_template("memories_print.html")


@guest_memories.route("/admin/guest-memories")
def admin_gallery():
    require_admin()

    try:
        records = load_guest_records()
    except Exception:
        current_app.logger.exception(
            "Could not retrieve admin guest memories."
        )
        abort(503)

    return render_template(
        "guest_memories_admin.html",
        memories=records,
        csrf_token=guest_csrf_token()
    )


@guest_memories.route(
    "/admin/guest-memories/approve/<photo_id>",
    methods=["POST"]
)
def approve_guest_photo(photo_id):
    require_admin()
    check_guest_csrf()

    if not photo_id.isalnum():
        abort(404)

    try:
        configure_cloudinary()
        cloudinary.uploader.add_context(
            {"approved": "true"},
            [f"{CLOUDINARY_FOLDER}/{photo_id}"]
        )
    except Exception:
        current_app.logger.exception("Guest photo approval failed.")
        flash("Could not approve this photo. Please try again.", "error")
        return redirect(url_for("guest_memories.admin_gallery"))

    flash("Guest photo approved and added to Shared Memories.", "success")
    return redirect(url_for("guest_memories.admin_gallery"))


@guest_memories.route(
    "/admin/guest-memories/approve-selected",
    methods=["POST"]
)
def approve_selected_guest_photos():
    require_admin()
    check_guest_csrf()

    photo_ids = list(dict.fromkeys(request.form.getlist("photo_ids")))
    photo_ids = [
        photo_id for photo_id in photo_ids
        if photo_id.isalnum()
    ]

    if not photo_ids:
        flash("Select at least one pending photo.", "error")
        return redirect(url_for("guest_memories.admin_gallery"))

    try:
        configure_cloudinary()
        public_ids = [
            f"{CLOUDINARY_FOLDER}/{photo_id}"
            for photo_id in photo_ids
        ]
        cloudinary.uploader.add_context(
            {"approved": "true"},
            public_ids
        )
    except Exception:
        current_app.logger.exception(
            "Bulk guest photo approval failed."
        )
        flash(
            "Could not approve the selected photos. Please try again.",
            "error"
        )
        return redirect(url_for("guest_memories.admin_gallery"))

    flash(
        f"{len(photo_ids)} guest photo(s) approved and added to Shared Memories.",
        "success"
    )
    return redirect(url_for("guest_memories.admin_gallery"))


@guest_memories.route(
    "/admin/guest-memories/delete/<photo_id>",
    methods=["POST"]
)
def delete_guest_photo(photo_id):
    require_admin()
    check_guest_csrf()

    if not photo_id.isalnum():
        abort(404)

    public_id = f"{CLOUDINARY_FOLDER}/{photo_id}"

    try:
        configure_cloudinary()

        result = cloudinary.uploader.destroy(
            public_id,
            resource_type="image",
            invalidate=True
        )

        if result.get("result") not in ("ok", "not found"):
            raise RuntimeError(
                "Cloudinary did not confirm photo deletion."
            )

    except Exception:
        current_app.logger.exception(
            "Cloudinary guest photo deletion failed."
        )
        flash(
            "Could not delete the guest photo. Please try again.",
            "error"
        )
        return redirect(
            url_for("guest_memories.admin_gallery")
        )

    flash("Guest photo deleted.", "success")

    return redirect(
        url_for("guest_memories.admin_gallery")
    )