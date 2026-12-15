#!/usr/bin/env python3
"""First-run setup: create config.json (login password + upload token).

Usage:  python3 setup.py
Prompts for the gallery password (or reads GALLERY_PASSWORD), writes
config.json (mode 600) with a PBKDF2 password hash, and writes the
generated upload token to upload_token.txt (mode 600). The upload token
is what puller.py / the SaveToGallery node use to push images in.
Refuses to overwrite an existing config.json unless --force is given.
"""
import base64, getpass, hashlib, json, os, secrets, sys

BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(BASE, "config.json")
TOKEN_FILE = os.path.join(BASE, "upload_token.txt")


def pbkdf2_encode(secret):
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", secret.encode(), salt, 600_000)
    return "pbkdf2_sha256$600000$%s$%s" % (
        base64.b64encode(salt).decode(), base64.b64encode(dk).decode())


def write_private(path, text):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(path, 0o600)


def main():
    if os.path.exists(CONFIG) and "--force" not in sys.argv:
        print("config.json already exists; use --force to regenerate "
              "(this resets the password and upload token).")
        return 1
    pw = os.environ.get("GALLERY_PASSWORD", "")
    if not pw:
        pw = getpass.getpass("Set gallery password: ")
        if pw != getpass.getpass("Repeat password: "):
            print("Passwords do not match.")
            return 1
    if len(pw) < 8:
        print("Password too short (min 8 characters).")
        return 1
    salt = secrets.token_hex(16)
    token = secrets.token_urlsafe(32)
    cfg = {
        "salt": salt,
        "password_hash_v2": pbkdf2_encode(pw),
        "token_hash": hashlib.sha256((salt + token).encode()).hexdigest(),
    }
    write_private(CONFIG, json.dumps(cfg, ensure_ascii=False))
    write_private(TOKEN_FILE, token + "\n")
    print("config.json written. Upload token saved to upload_token.txt")
    print("(keep both private; the token goes into puller / SaveToGallery).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
