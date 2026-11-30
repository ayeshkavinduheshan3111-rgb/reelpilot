import os
import io
import json
import time
import pytz
import requests
from datetime import datetime, timezone
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload

GRAPH_API_VERSION = "v21.0"
VIDEO_EXTS = (".mp4", ".mov", ".mkv")
IMAGE_EXTS = (".jpg", ".jpeg", ".png")

def get_drive_service():
    creds_json = json.loads(os.environ["GDRIVE_SERVICE_ACCOUNT"])
    creds = service_account.Credentials.from_service_account_info(
        creds_json, scopes=["https://www.googleapis.com/auth/drive"]
    )
    return build("drive", "v3", credentials=creds)

def list_folder_files(service, folder_id):
    query = f"'{folder_id}' in parents and trashed = false"
    results = service.files().list(
        q=query,
        fields="files(id, name, mimeType, createdTime)",
        orderBy="createdTime asc"
    ).execute()
    return results.get("files", [])

def download_file(service, file_id, dest_path):
    request = service.files().get_media(fileId=file_id)
    with io.FileIO(dest_path, "wb") as fh:
        downloader = MediaIoBaseDownload(fh, request)
        done = False
        while not done:
            _, done = downloader.next_chunk()

def move_file(service, file_id, old_parent, new_parent):
    service.files().update(
        fileId=file_id,
        addParents=new_parent,
        removeParents=old_parent,
        fields="id, parents"
    ).execute()

def parse_txt_metadata(txt_path):
    caption, hashtags, keywords = [], [], []
    section = None
    with open(txt_path, "r", encoding="utf-8") as f:
        for line in f:
            stripped = line.strip()
            upper = stripped.upper()
            if upper.startswith("CAPTION:"):
                section = "caption"
                rem = stripped[8:].strip()
                if rem:
                    caption.append(rem)
            elif upper.startswith("HASHTAGS:"):
                section = "hashtags"
                rem = stripped[9:].strip()
                if rem:
                    hashtags.append(rem)
            elif upper.startswith("KEYWORDS:"):
                section = "keywords"
                rem = stripped[9:].strip()
                if rem:
                    keywords.append(rem)
            else:
                if section == "caption":
                    caption.append(line.rstrip())
                elif section == "hashtags" and stripped:
                    hashtags.append(stripped)
                elif section == "keywords" and stripped:
                    keywords.append(stripped)

    return "\n".join(caption).strip(), " ".join(hashtags).strip(), ", ".join(keywords).strip()

def post_first_comment(object_id, comment_text, access_token):
    if not comment_text:
        return
    time.sleep(8)
    url = f"https://graph.facebook.com/{GRAPH_API_VERSION}/{object_id}/comments"
    requests.post(url, data={"message": comment_text, "access_token": access_token})

def publish_reel(page_id, access_token, video_path, caption, hashtags):
    base_url = f"https://graph.facebook.com/{GRAPH_API_VERSION}/{page_id}/video_reels"

    r1 = requests.post(base_url, data={"upload_phase": "start", "access_token": access_token}).json()
    if "video_id" not in r1:
        raise Exception(f"Reel start failed: {r1}")
    video_id = r1["video_id"]
    upload_url = r1["upload_url"]

    file_size = os.path.getsize(video_path)
    headers = {
        "Authorization": f"OAuth {access_token}",
        "offset": "0",
        "file_size": str(file_size)
    }
    with open(video_path, "rb") as vf:
        r2 = requests.post(upload_url, headers=headers, data=vf).json()
    if not r2.get("success"):
        raise Exception(f"Reel upload failed: {r2}")

    r3 = requests.post(base_url, data={
        "upload_phase": "finish",
        "video_id": video_id,
        "video_state": "PUBLISHED",
        "description": caption,
        "access_token": access_token
    }).json()
    if not r3.get("success"):
        raise Exception(f"Reel publish failed: {r3}")

    post_first_comment(video_id, hashtags, access_token)
    return video_id, f"https://www.facebook.com/reel/{video_id}"

def publish_photo(page_id, access_token, image_path, caption, hashtags):
    url = f"https://graph.facebook.com/{GRAPH_API_VERSION}/{page_id}/photos"
    with open(image_path, "rb") as img:
        r = requests.post(
            url,
            files={"source": img},
            data={"caption": caption, "access_token": access_token}
        ).json()
    if "id" not in r:
        raise Exception(f"Photo publish failed: {r}")
    post_id = r.get("post_id", r["id"])
    post_first_comment(post_id, hashtags, access_token)
    return post_id, f"https://www.facebook.com/{post_id}"

def is_time_due(schedule_times, tz_name, last_slot):
    tz = pytz.timezone(tz_name)
    now = datetime.now(tz)
    today_str = now.strftime("%Y-%m-%d")
    current_minutes = now.hour * 60 + now.minute

    for t in schedule_times:
        t = t.strip()
        if ":" not in t:
            continue
        h, m = map(int, t.split(":"))
        sched_minutes = h * 60 + m
        slot_key = f"{today_str}_{t}"
        if 0 <= (current_minutes - sched_minutes) <= 35 and last_slot != slot_key:
            return True, slot_key
    return False, None

def main():
    with open("config.json", "r", encoding="utf-8") as f:
        config = json.load(f)

    if os.path.exists("status.json"):
        with open("status.json", "r", encoding="utf-8") as f:
            status = json.load(f)
    else:
        status = {"pages": {}}

    force_page_id = os.environ.get("FORCE_PAGE_ID", "").strip()
    drive = get_drive_service()

    for page in config.get("pages", []):
        pid = page["id"]
        if pid not in status["pages"]:
            status["pages"][pid] = {
                "name": page["name"],
                "queue_count": 0,
                "last_slot": "",
                "last_run": "",
                "last_error": "",
                "history": []
            }

        p_status = status["pages"][pid]
        p_status["name"] = page["name"]
        p_status["enabled"] = page.get("enabled", True)
        p_status["schedule_times"] = page.get("schedule_times", [])
        p_status["timezone"] = page.get("timezone", "Asia/Colombo")

        try:
            files = list_folder_files(drive, page["to_post_folder_id"])
            media_files = [f for f in files if f["name"].lower().endswith(VIDEO_EXTS + IMAGE_EXTS)]
            txt_map = {os.path.splitext(f["name"])[0]: f for f in files if f["name"].lower().endswith(".txt")}
            p_status["queue_count"] = len(media_files)
        except Exception as e:
            p_status["last_error"] = f"Drive read error: {str(e)}"
            continue

        is_forced = (force_page_id == pid)
        if not is_forced:
            if not page.get("enabled", True):
                continue
            due, slot_key = is_time_due(
                page.get("schedule_times", []),
                page.get("timezone", "Asia/Colombo"),
                p_status.get("last_slot", "")
            )
            if not due:
                continue
        else:
            slot_key = f"manual_{int(time.time())}"

        if not media_files:
            p_status["last_error"] = "No media files in To_Post folder."
            continue

        target_media = media_files[0]
        base_name, ext = os.path.splitext(target_media["name"])
        ext = ext.lower()
        target_txt = txt_map.get(base_name)

        access_token = os.environ.get(page["token_secret_name"])
        if not access_token:
            p_status["last_error"] = f"Missing secret: {page['token_secret_name']}"
            continue

        try:
            local_media = f"/tmp/{target_media['name']}"
            download_file(drive, target_media["id"], local_media)

            caption, hashtags, keywords = "", "", ""
            if target_txt:
                local_txt = f"/tmp/{target_txt['name']}"
                download_file(drive, target_txt["id"], local_txt)
                caption, hashtags, keywords = parse_txt_metadata(local_txt)

            if ext in VIDEO_EXTS:
                fb_id, fb_url = publish_reel(page["fb_page_id"], access_token, local_media, caption, hashtags)
                post_type = "Reel"
            else:
                fb_id, fb_url = publish_photo(page["fb_page_id"], access_token, local_media, caption, hashtags)
                post_type = "Photo"

            move_file(drive, target_media["id"], page["to_post_folder_id"], page["posted_folder_id"])
            if target_txt:
                move_file(drive, target_txt["id"], page["to_post_folder_id"], page["posted_folder_id"])

            now_iso = datetime.now(pytz.timezone(page.get("timezone", "Asia/Colombo"))).strftime("%Y-%m-%d %H:%M")
            p_status["last_slot"] = slot_key
            p_status["last_run"] = now_iso
            p_status["last_error"] = ""
            p_status["queue_count"] = max(0, len(media_files) - 1)
            p_status["history"].insert(0, {
                "file": target_media["name"],
                "type": post_type,
                "caption": caption[:80],
                "time": now_iso,
                "url": fb_url
            })
            p_status["history"] = p_status["history"][:30]

        except Exception as e:
            p_status["last_error"] = str(e)

    status["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    with open("status.json", "w", encoding="utf-8") as f:
        json.dump(status, f, indent=2, ensure_ascii=False)

if __name__ == "__main__":
    main()
