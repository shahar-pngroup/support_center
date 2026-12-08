"""מייל + S3 (העלאה וקישורים זמניים)"""
import os
import smtplib
import logging
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from urllib.parse import urlparse, unquote

import boto3
from botocore.config import Config

log = logging.getLogger(__name__)

S3_BUCKET  = os.getenv("AWS_S3_BUCKET", "")
S3_REGION  = "eu-north-1"
SIGNED_URL_SECONDS = 3600


def send_email(subject, body, to_email, cc_email=""):
    from_email = "pngis@pngroup.co.il"
    msg = MIMEMultipart()
    msg["From"]    = from_email
    msg["To"]      = to_email
    msg["Subject"] = subject
    if cc_email:
        msg["Cc"] = cc_email
    msg.attach(MIMEText(body, "plain"))
    recipients = [to_email] + ([cc_email] if cc_email else [])
    with smtplib.SMTP("smtp.office365.com", 587) as server:
        server.starttls()
        server.login(from_email, os.getenv("SMTP_PASSWORD", ""))
        server.sendmail(from_email, recipients, msg.as_string())


def _s3():
    return boto3.client(
        "s3",
        region_name           = S3_REGION,
        endpoint_url          = f"https://s3.{S3_REGION}.amazonaws.com",
        config                = Config(signature_version="s3v4", s3={"addressing_style": "virtual"}),
        aws_access_key_id     = os.getenv("AWS_ACCESS_KEY_ID"),
        aws_secret_access_key = os.getenv("AWS_SECRET_ACCESS_KEY"),
    )


def s3_upload(file_key, data: bytes, content_type: str):
    """מעלה ומחזיר את הכתובת הקבועה (נשמרת ב-Airtable כמו היום, כדי שמערכות אחרות ימשיכו לעבוד)"""
    _s3().put_object(Bucket=S3_BUCKET, Key=file_key, Body=data,
                     ContentType=content_type or "application/octet-stream")
    return f"https://{S3_BUCKET}.s3.{S3_REGION}.amazonaws.com/{file_key}"


def sign_url(url: str) -> str:
    """כתובת מה-bucket שלנו → קישור זמני (שעה). כל כתובת אחרת חוזרת כמו שהיא."""
    if not url or not S3_BUCKET:
        return url
    try:
        p = urlparse(url)
        if p.hostname not in (f"{S3_BUCKET}.s3.{S3_REGION}.amazonaws.com", f"{S3_BUCKET}.s3.amazonaws.com"):
            return url
        key = unquote(p.path.lstrip("/"))
        return _s3().generate_presigned_url(
            "get_object", Params={"Bucket": S3_BUCKET, "Key": key}, ExpiresIn=SIGNED_URL_SECONDS
        )
    except Exception as e:
        log.warning("sign_url failed: %s", e)
        return url
