"""发布到 Gitee：Release 附件 + 静态 feed 提交。

客户端更新链路（selfhost）全部落在 Gitee 公开仓 yjxhome/aiapi-release：
  · 安装包 → Release 附件（attach_files 上传，浏览器地址形如
    /releases/download/{tag}/{name}，跳转 attach_files → foruda.gitee.com 均实测可用）；
  · feed → 仓库 master 分支 feeds/updates/{releases.json,app.json}，
    客户端走 raw 文件地址读取（302 → raw.giteeusercontent.com，签名 URL）。

实测要点（2026-12-06）：
  · 创建 Release 时 target_commitish=master 会自动创建缺失的 tag；
  · attach_files 成功返回 201 + JSON（含 id/name/size/browser_download_url）；
  · Release 详情 assets 含附件但只有 name/browser_download_url，没有 size/digest，
    所以 size/sha256 由本脚本自己算好写进 feed；
  · Gitee 没有草稿态，Release 创建即公开 —— 先建 Release 再传附件，
    中间窗口内 feed 尚未提交，客户端还看不到这版，顺序是安全的。

只依赖标准库 + curl（大文件上传走 curl，避免把 600MB 安装包读进内存）。
"""

import argparse
import base64
import json
import os
import subprocess
import sys
import time
from functools import cmp_to_key
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from website_release_common import (
    expected_file_count, expected_names, file_sha256, redact, summary, validate_tag,
    _compare_versions,
)

GITEE_REPO = "yjxhome/aiapi-release"
API_BASE = f"https://gitee.com/api/v5/repos/{GITEE_REPO}"
WEB_BASE = f"https://gitee.com/{GITEE_REPO}"
FEED_BRANCH = "master"
MAX_NOTES_CHARS = 8000
MAX_RELEASES_IN_FEED = 30


def token():
    value = os.environ.get("GITEE_TOKEN", "")
    if not value or value != value.strip():
        raise RuntimeError("GITEE_TOKEN 未配置或首尾存在多余空白")
    return value


def api(path, method="GET", payload=None, allow_missing=False, retries=3):
    """Gitee v5 JSON 接口。path 以 / 开头、相对 repos/{repo} 之外用全路径。"""
    separator = "&" if "?" in path else "?"
    url = f"https://gitee.com/api/v5{path}{separator}access_token={token()}"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json; charset=utf-8"} if data is not None else {}
    for attempt in range(retries):
        request = Request(url, data=data, method=method, headers=headers)
        try:
            with urlopen(request, timeout=60) as response:
                raw = response.read()
                return json.loads(raw) if raw else None
        except HTTPError as error:
            detail = error.read(65536).decode("utf-8", errors="replace")
            if allow_missing and error.code == 404:
                return None
            if error.code in (403, 429, 500, 502, 503, 504) and attempt + 1 < retries:
                time.sleep(2 ** attempt + 1)
                continue
            raise RuntimeError(f"Gitee API {method} {path} 失败：HTTP {error.code} {redact(detail)}") from error
        except (URLError, TimeoutError, OSError) as error:
            if attempt + 1 < retries:
                time.sleep(2 ** attempt + 1)
                continue
            raise RuntimeError(f"无法连接 Gitee API：{redact(str(error))}") from error
    return None


def upload_attachment(release_id, path, name):
    """attach_files 上传（curl multipart）。返回浏览器下载地址。"""
    command = [
        "curl", "-sS", "--fail-with-body", "--max-time", "1800",
        "-X", "POST", f"{API_BASE}/releases/{release_id}/attach_files",
        "-F", f"access_token={token()}",
        "-F", f"file=@{path};filename={name}",
    ]
    result = subprocess.run(command, capture_output=True, timeout=1900)
    if result.returncode:
        raise RuntimeError(f"{name} 上传 Gitee 失败：" + redact(result.stderr.decode("utf-8", errors="replace") or result.stdout.decode("utf-8", errors="replace")))
    info = json.loads(result.stdout)
    url = info.get("browser_download_url")
    if not url:
        raise RuntimeError(f"{name} 上传响应缺少下载地址")
    summary(f"Gitee 附件已上传：{name}")
    return url


def read_file(path):
    return api(f"/repos/{GITEE_REPO}/contents/{quote(path)}?ref={FEED_BRANCH}", allow_missing=True)


def write_file(path, value, message):
    body = json.dumps(value, ensure_ascii=False, indent=1).encode("utf-8") + b"\n"
    payload = {
        "content": base64.b64encode(body).decode("ascii"),
        "message": message,
        "branch": FEED_BRANCH,
    }
    existing = read_file(path)
    if existing:
        old = base64.b64decode(existing.get("content", ""))
        if old == body:
            return False
        payload["sha"] = existing["sha"]
        api(f"/repos/{GITEE_REPO}/contents/{quote(path)}", method="PUT", payload=payload)
        return True
    api(f"/repos/{GITEE_REPO}/contents/{quote(path)}", method="POST", payload=payload)
    return True


def collect_files(directory, tag):
    files = []
    for name in expected_names(tag):
        path = directory / name
        if path.is_symlink() or not path.is_file():
            raise RuntimeError(f"缺少原始构建文件：{name}")
        files.append({"path": path, "name": name,
                      "size": path.stat().st_size, "digest": f"sha256:{file_sha256(path)}"})
    return files


def publish(args):
    tag = validate_tag(args.tag)
    files = collect_files(args.directory, tag)
    notes = (args.directory / "notes.md").read_text(encoding="utf-8").strip()
    if not notes:
        raise RuntimeError("源码 tag 的发布正文为空")
    if len(notes) > MAX_NOTES_CHARS:
        notes = notes[:MAX_NOTES_CHARS] + f"\n\n> 完整日志见 {WEB_BASE}/releases/{tag}"
    prerelease = "-" in tag.split("+", 1)[0]

    release = api(f"/repos/{GITEE_REPO}/releases/tags/{quote(tag, safe='')}", allow_missing=True)
    if release is None:
        release = api(f"/repos/{GITEE_REPO}/releases", method="POST", payload={
            "tag_name": tag, "name": tag, "body": notes,
            "target_commitish": FEED_BRANCH, "prerelease": prerelease,
        })
        summary(f"Gitee Release 已创建：{tag}")
    elif (release.get("body") or "").strip() != notes:
        api(f"/repos/{GITEE_REPO}/releases/{release['id']}", method="PATCH",
            payload={"name": tag, "body": notes, "prerelease": prerelease})
        summary(f"Gitee Release 正文已更新：{tag}")

    existing = {asset.get("name"): asset for asset in release.get("assets", [])}
    assets = []
    for file in files:
        if file["name"] in existing:
            url = existing[file["name"]]["browser_download_url"]
            summary(f"附件已存在，跳过上传：{file['name']}")
        else:
            url = upload_attachment(release["id"], file["path"], file["name"])
        assets.append({"name": file["name"], "browser_download_url": url,
                       "size": file["size"], "digest": file["digest"]})

    if len(assets) != expected_file_count(tag):
        raise RuntimeError("附件数量与预期不符，未更新 feed")

    update_feeds(tag, notes, prerelease, release.get("created_at") or "", assets)
    summary(f"Gitee 发布完成：{WEB_BASE}/releases/{tag}（{len(assets)} 份文件）")


def update_feeds(tag, notes, prerelease, published_at, assets):
    entry = {
        "tag_name": tag,
        "name": tag,
        "draft": False,
        "prerelease": prerelease,
        "html_url": f"{WEB_BASE}/releases/{tag}",
        "published_at": published_at,
        "body": notes,
        "assets": assets,
    }
    current = read_file("feeds/updates/releases.json")
    feed = json.loads(base64.b64decode(current["content"])) if current else {}
    releases = [item for item in feed.get("releases", []) if item.get("tag_name") != tag]
    releases.append(entry)
    releases.sort(key=cmp_to_key(lambda left, right: _compare_versions(
        left.get("tag_name", "v0.0.0"), right.get("tag_name", "v0.0.0"))), reverse=True)
    releases = releases[:MAX_RELEASES_IN_FEED]
    changed = write_file("feeds/updates/releases.json",
                         {"repository": GITEE_REPO, "releases": releases},
                         f"release: {tag}")

    empty_rule = {"minimum_version": "", "target_version": "", "message": ""}
    current = read_file("feeds/updates/app.json")
    app = json.loads(base64.b64decode(current["content"])) if current else {}
    app.setdefault("schema", 1)
    app.setdefault("app", {})
    app["app"]["repo"] = GITEE_REPO
    force = app["app"].setdefault("force_update", {})
    force.setdefault("stable", dict(empty_rule))
    force.setdefault("beta", dict(empty_rule))
    changed |= write_file("feeds/updates/app.json", app, f"release: {tag} app index")
    summary("feed 已提交" if changed else "feed 无变化")


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    publish_cmd = commands.add_parser("publish")
    publish_cmd.add_argument("--tag", required=True)
    publish_cmd.add_argument("--directory", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "publish":
        publish(args)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print("::error::" + redact(str(error)), file=sys.stderr)
        sys.exit(1)
