"""SOH CSV processor: upload a CSV, render its rows, archive the file.

Storage backend is chosen at startup: if S3_BUCKET is set, files go to S3
via boto3; otherwise they land in UPLOAD_DIR so the app stays fully
functional on a laptop or minikube without AWS credentials.
"""

import csv
import io
import os
import re
from datetime import datetime, timezone

from flask import Flask, flash, redirect, render_template, request, url_for
from werkzeug.utils import secure_filename

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 5 * 1024 * 1024  # 5 MiB upload cap
app.secret_key = os.environ.get("SECRET_KEY", "dev-only-not-secret")

S3_BUCKET = os.environ.get("S3_BUCKET", "")
S3_PREFIX = os.environ.get("S3_PREFIX", "uploads/")
UPLOAD_DIR = os.environ.get("UPLOAD_DIR", "/tmp/csv-uploads")

# data.csv ships without a header row; these labels match its columns.
COLUMNS = ["Item ID", "Product Name", "Price"]

if S3_BUCKET:
    import boto3

    s3 = boto3.client("s3")


# Stored names are "<UTC stamp>-<original name>"; strip the stamp for display.
STORED_PREFIX_RE = re.compile(r"^\d{8}T\d{6}Z-")


def storage_mode() -> str:
    return f"S3 ({S3_BUCKET})" if S3_BUCKET else "local"


def human_size(num: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if num < 1024 or unit == "GB":
            return f"{num:.0f} {unit}" if unit == "B" else f"{num:.1f} {unit}"
        num /= 1024


def store_file(name: str, data: bytes) -> None:
    if S3_BUCKET:
        s3.put_object(Bucket=S3_BUCKET, Key=S3_PREFIX + name, Body=data)
    else:
        os.makedirs(UPLOAD_DIR, exist_ok=True)
        with open(os.path.join(UPLOAD_DIR, name), "wb") as f:
            f.write(data)


def list_history() -> list[dict]:
    """Previously processed files, newest first.

    Listed from the storage backend on every request rather than kept in
    memory, so history survives pod restarts and stays consistent when the
    HPA runs several replicas.
    """
    entries = []
    if S3_BUCKET:
        resp = s3.list_objects_v2(Bucket=S3_BUCKET, Prefix=S3_PREFIX)
        for obj in resp.get("Contents", []):
            entries.append(
                {
                    "name": STORED_PREFIX_RE.sub("", obj["Key"][len(S3_PREFIX):]),
                    "size": human_size(obj["Size"]),
                    "when": obj["LastModified"],
                }
            )
    elif os.path.isdir(UPLOAD_DIR):
        for fname in os.listdir(UPLOAD_DIR):
            path = os.path.join(UPLOAD_DIR, fname)
            entries.append(
                {
                    "name": STORED_PREFIX_RE.sub("", fname),
                    "size": human_size(os.path.getsize(path)),
                    "when": datetime.fromtimestamp(
                        os.path.getmtime(path), tz=timezone.utc
                    ),
                }
            )
    entries.sort(key=lambda e: e["when"], reverse=True)
    return entries


def parse_csv(data: bytes) -> list[list[str]]:
    text = data.decode("utf-8-sig", errors="replace")
    reader = csv.reader(io.StringIO(text))
    return [[cell.strip() for cell in row] for row in reader if row]


@app.route("/")
def index():
    return render_template(
        "index.html", history=list_history(), storage=storage_mode(), rows=None
    )


@app.route("/upload", methods=["POST"])
def upload():
    file = request.files.get("file")
    if file is None or file.filename == "":
        flash("Choose a CSV file first.")
        return redirect(url_for("index"))
    if not file.filename.lower().endswith(".csv"):
        flash("Only .csv files are accepted.")
        return redirect(url_for("index"))

    data = file.read()
    rows = parse_csv(data)

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    stored_name = f"{stamp}-{secure_filename(file.filename)}"
    store_file(stored_name, data)

    # Same page as the index, with the parsed rows rendered inline under
    # the upload form.
    return render_template(
        "index.html",
        history=list_history(),
        storage=storage_mode(),
        filename=file.filename,
        stored_name=stored_name,
        columns=COLUMNS,
        rows=rows,
    )


@app.route("/healthz")
def healthz():
    return "ok", 200


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000, debug=True)
