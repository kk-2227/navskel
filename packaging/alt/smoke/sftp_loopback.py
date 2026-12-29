import base64
import hashlib
import json
import os
from pathlib import Path
import pwd
import shutil
import signal
import socket
import subprocess
import sys
import time

import paramiko

from navskel.sftp import SftpError, SftpErrorCode, TransferDirection, TransferRequest
from navskel.sftp_backend import ParamikoDirectory, remote_file_backend, verified_upload_opener
from navskel.sftp_transfers import copy_download_blocks, open_download_target


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def wait_not_running(proc: subprocess.Popen, timeout: float = 10.0) -> int:
    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        return proc.wait(timeout=5)


def main() -> None:
    lab = Path("/tmp/sftp-lab")
    if lab.exists():
        shutil.rmtree(lab)
    lab.mkdir(mode=0o755)
    home = Path("/tmp/sftp-lab-home")
    subprocess.run(["useradd", "-m", "-d", str(home), "-s", "/bin/bash", "sftpuser"], check=True)
    subprocess.run(["usermod", "-p", "$6$navskelLoopback$000000000000000000000000000000000000000000000000", "sftpuser"], check=True)
    pw = pwd.getpwnam("sftpuser")

    ssh_dir = home / ".ssh"
    ssh_dir.mkdir(mode=0o700, exist_ok=True)
    os.chown(ssh_dir, pw.pw_uid, pw.pw_gid)

    host_key = lab / "ssh_host_ed25519_key"
    client_key = lab / "id_ed25519"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(host_key)], check=True)
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(client_key)], check=True)

    pub_fields = (host_key.with_suffix(".pub")).read_text().split()
    (ssh_dir / "authorized_keys").write_text(
        (client_key.with_suffix(".pub")).read_text(), encoding="utf-8")
    for p in (ssh_dir / "authorized_keys",):
        os.chown(p, pw.pw_uid, pw.pw_gid)
        p.chmod(0o600)
    ssh_dir.chmod(0o700)
    home.chmod(0o755)

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    sftp_server = "/usr/lib/openssh/sftp-server"
    assert Path(sftp_server).is_file(), sftp_server
    os.makedirs("/run/sshd", exist_ok=True)
    os.chmod("/run/sshd", 0o755)
    os.makedirs("/var/empty", exist_ok=True)
    os.chown("/var/empty", 0, 0)
    os.chmod("/var/empty", 0o755)

    cfg = lab / "sshd_config"
    cfg.write_text(
        f"Port {port}\n"
        "ListenAddress 127.0.0.1\n"
        f"HostKey {host_key}\n"
        f"PidFile {lab / 'sshd.pid'}\n"
        "UsePAM no\n"
        "StrictModes no\n"
        "PermitRootLogin no\n"
        "PasswordAuthentication no\n"
        "KbdInteractiveAuthentication no\n"
        "PubkeyAuthentication yes\n"
        "AuthorizedKeysFile /tmp/sftp-lab-home/.ssh/authorized_keys\n"
        "AllowAgentForwarding no\n"
        "AllowTcpForwarding no\n"
        "X11Forwarding no\n"
        f"Subsystem sftp {sftp_server}\n",
        encoding="utf-8",
    )
    subprocess.run(["/usr/sbin/sshd", "-t", "-f", str(cfg)], check=True)

    known_hosts = lab / "known_hosts"
    known_hosts.write_text(f"[127.0.0.1]:{port} {pub_fields[0]} {pub_fields[1]}\n", encoding="utf-8")
    known_hosts.chmod(0o644)

    remote_root = home / "remote"
    remote_root.mkdir(mode=0o755)
    os.chown(remote_root, pw.pw_uid, pw.pw_gid)
    remote_root_b = os.fsencode(str(remote_root))

    log_file = (lab / "sshd.log").open("wb")
    sshd = subprocess.Popen(
        ["/usr/sbin/sshd", "-D", "-e", "-f", str(cfg)],
        stdout=log_file, stderr=subprocess.STDOUT, start_new_session=True,
    )
    client = paramiko.SSHClient()
    try:
        deadline = time.monotonic() + 15
        ready = False
        while time.monotonic() < deadline:
            if sshd.poll() is not None:
                raise RuntimeError("sshd exited before ready")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1):
                    ready = True
                    break
            except OSError:
                time.sleep(0.2)
        assert ready, "Loopback sshd port did not become ready"

        client.load_host_keys(str(known_hosts))
        client.set_missing_host_key_policy(paramiko.RejectPolicy())
        client.connect(
            "127.0.0.1", port=port, username="sftpuser", key_filename=str(client_key),
            look_for_keys=False, allow_agent=False, timeout=15,
        )
        transport = client.get_transport()
        assert transport is not None and transport.is_active()
        remote_server_key = transport.get_remote_server_key().asbytes()
        assert remote_server_key == base64.b64decode(pub_fields[1]), "Server host key differs from generated key"
        sftp = client.open_sftp()
        assert sftp is not None

        paramiko_file = Path(paramiko.__file__)
        paramiko_owner = subprocess.check_output(
            ["rpm", "-qf", "--qf", "%{NAME}-%{VERSION}-%{RELEASE}", str(paramiko_file)], text=True)
        assert paramiko_owner.startswith("python3-module-paramiko-"), paramiko_owner

        backend = remote_file_backend(sftp, transport=transport)
        assert not backend.is_closed()
        open_upload = verified_upload_opener(sftp)

        uploaded_hashes: dict[str, str] = {}

        def put_verified(data: bytes, final_path_b: bytes) -> None:
            part_path_b = final_path_b + b".part-smoke"
            try:
                backend.lstat(final_path_b)
                raise AssertionError(f"Remote target already existed: {final_path_b!r}")
            except OSError:
                pass
            u = open_upload(part_path_b)
            try:
                view = memoryview(data)
                while view:
                    n = u.write(view)
                    assert n > 0
                    view = view[n:]
                u.flush()
                attrs = u.ownership_attributes()
                assert attrs is not None and attrs.st_size == len(data), attrs
                u.close()
            except BaseException:
                u.abort()
                raise
            check_f = backend.open_read(part_path_b)
            try:
                got = b""
                while True:
                    chunk = check_f.read(65536)
                    if not chunk:
                        break
                    got += chunk
            finally:
                check_f.close()
            assert got == data, "Uploaded temp file content mismatch before publish"
            backend.rename(part_path_b, final_path_b)
            uploaded_hashes[final_path_b.decode("utf-8", "surrogateescape")] = sha256(data)

        local_out = Path("/tmp/sftp-lab-local")
        local_out.mkdir(mode=0o700)

        def download_targeted(remote_b: bytes, local_dir: Path, raw_name: bytes) -> int:
            req = TransferRequest(
                session_id="loopback", generation_id=1, transfer_id=sha256(remote_b)[:12],
                owner_id="smoke", navigation_generation=1,
                parent_path=str(local_dir), direction=TransferDirection.DOWNLOAD,
                raw_name=raw_name, local_path=str(local_dir),
            )
            target = open_download_target(req)
            try:
                info = backend.stat(remote_b)
                rf = backend.open_read(remote_b)
                try:
                    transferred = copy_download_blocks(rf, target.write, int(info.st_size))
                finally:
                    rf.close()
                target.close(remove_partial=False)
                return transferred
            except BaseException:
                target.close(remove_partial=True)
                raise

        single_bytes = hashlib.shake_256(b"navskel-fedora-single-file").digest(300000)
        single_local_in = Path("/tmp/single-in.bin")
        single_local_in.write_bytes(single_bytes)
        single_remote = os.path.join(remote_root_b, b"single.bin")
        put_verified(single_bytes, single_remote)
        dl_dir = local_out / "single"
        dl_dir.mkdir()
        n_single = download_targeted(single_remote, dl_dir, b"single.bin")
        assert n_single == len(single_bytes)
        assert (dl_dir / "single.bin").read_bytes() == single_bytes

        tree_spec = {
            b"root-a.txt": hashlib.shake_256(b"tree-a").digest(4097),
            b"sub1/file-b.bin": hashlib.shake_256(b"tree-b").digest(180000),
            b"sub1/deep/file-c.bin": hashlib.shake_256(b"tree-c").digest(131072),
            b"sub2/empty.bin": b"",
            b"sub2/deep-ru-\xd0\xb8\xd0\xbc\xd1\x8f.txt": "Содержимое дерева\n".encode("utf-8"),
        }
        tree_remote_root = os.path.join(remote_root_b, b"tree-src")
        backend.mkdir(tree_remote_root)
        for rel_b, content in tree_spec.items():
            parts = rel_b.split(b"/")
            cur = tree_remote_root
            for part in parts[:-1]:
                cur = os.path.join(cur, part)
                try:
                    backend.lstat(cur)
                except OSError:
                    backend.mkdir(cur)
            put_verified(content, os.path.join(cur, parts[-1]))

        downloaded_tree = {}
        for rel_b, content in tree_spec.items():
            rel_str = os.fsdecode(rel_b)
            parts_b = rel_b.split(b"/")
            local_dir = local_out / "tree-dl" / os.fsdecode(os.path.join(*parts_b[:-1])) if len(parts_b) > 1 else local_out / "tree-dl"
            local_dir.mkdir(parents=True, exist_ok=True)
            remote_file_b = os.path.join(tree_remote_root, rel_b)
            n = download_targeted(remote_file_b, local_dir, parts_b[-1])
            assert n == len(content)
            data_got = (local_dir / os.fsdecode(parts_b[-1])).read_bytes()
            assert data_got == content, rel_str
            downloaded_tree[rel_str] = sha256(data_got)

        sentinel_name = b"existing.bin"
        sentinel_path = dl_dir / "existing.bin"
        sentinel_path.write_bytes(b"ORIGINAL_SENTINEL_DO_NOT_OVERWRITE")
        before_names = sorted(p.name for p in dl_dir.iterdir())
        no_overwrite_refused = False
        req_exists = TransferRequest(
            session_id="loopback", generation_id=1, transfer_id="exists-check",
            owner_id="smoke", navigation_generation=1,
            parent_path=str(dl_dir), direction=TransferDirection.DOWNLOAD,
            raw_name=sentinel_name, local_path=str(dl_dir),
        )
        try:
            open_download_target(req_exists)
        except SftpError as exc:
            no_overwrite_refused = exc.code is SftpErrorCode.NAME_EXISTS
        assert no_overwrite_refused, "Existing local target was not refused with NAME_EXISTS"
        assert sentinel_path.read_bytes() == b"ORIGINAL_SENTINEL_DO_NOT_OVERWRITE"
        assert sorted(p.name for p in dl_dir.iterdir()) == before_names

        raw_weird = b"raw-\xff\xfe-name.bin"
        weird_full = os.path.join(remote_root_b, raw_weird)
        fd = os.open(weird_full, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        try:
            os.write(fd, b"raw-bytes-payload")
        finally:
            os.close(fd)
        os.chown(weird_full, pw.pw_uid, pw.pw_gid)

        d_ordinary = backend.open_directory(remote_root_b)
        ordinary_entries = []
        try:
            for entry in d_ordinary:
                ordinary_entries.append({
                    "filename": entry.filename,
                    "raw_hex": entry.raw_filename.hex(),
                    "display_name": entry.display_name,
                    "undecodable": entry.undecodable,
                    "kind": entry.kind.value,
                })
        finally:
            d_ordinary.close(remote=True)
        ordinary_raw = [bytes.fromhex(e["raw_hex"]) for e in ordinary_entries]
        assert b"single.bin" in ordinary_raw and b"tree-src" in ordinary_raw and raw_weird in ordinary_raw
        weird_entry = next(e for e in ordinary_entries if bytes.fromhex(e["raw_hex"]) == raw_weird)
        assert weird_entry["undecodable"] and weird_entry["filename"] is None, weird_entry

        d_bounded = ParamikoDirectory(sftp, remote_root_b, bounded=True)
        bounded_raw = []
        try:
            for attr, raw_name in d_bounded:
                bounded_raw.append(raw_name)
        finally:
            d_bounded.close(remote=True)
        assert set(bounded_raw) >= {b"single.bin", b"tree-src", raw_weird}, bounded_raw

        f_raw = backend.open_read(weird_full)
        try:
            assert f_raw.read(100) == b"raw-bytes-payload"
        finally:
            f_raw.close()

        raw_up_name = b"up-\xfe\xff-name.bin"
        put_verified(b"uploaded-raw-bytes", os.path.join(remote_root_b, raw_up_name))
        d_check = backend.open_directory(remote_root_b)
        try:
            names_after_raw_up = [e.raw_filename for e in d_check]
        finally:
            d_check.close(remote=True)
        assert raw_up_name in names_after_raw_up, names_after_raw_up
        f_raw_up = backend.open_read(os.path.join(remote_root_b, raw_up_name))
        try:
            assert f_raw_up.read(100) == b"uploaded-raw-bytes"
        finally:
            f_raw_up.close()

        assert not any(name.endswith(b".part-smoke") for name in bounded_raw), bounded_raw
        sftp.close()
        client.close()
        assert transport is not None and not transport.is_active(), "Transport still active after close"

        result = {
            "passed": True,
            "phase": "loopback-openssh-sftp-backend-A",
            "server": "OpenSSH /usr/sbin/sshd + /usr/lib/openssh/sftp-server on 127.0.0.1 (loopback inside disposable clean chroot only)",
            "host_key_policy": "load_host_keys(explicit generated host key) + RejectPolicy (no AutoAdd)",
            "allow_agent": False,
            "paramiko_owner_package": paramiko_owner,
            "paramiko_module": str(paramiko_file),
            "single_file_upload_bytes": len(single_bytes),
            "single_file_download_bytes": n_single,
            "tree_files_uploaded_and_downloaded": len(downloaded_tree),
            "tree_sha256_verified": downloaded_tree,
            "ordinary_listing_entry_count": len(ordinary_entries),
            "bounded_private_listing_entry_count": len(bounded_raw),
            "bounded_listing_supported": True,
            "raw_byte_filename_listed_and_read": True,
            "raw_byte_filename_uploaded_and_listed": True,
            "undecodable_display_name_escaped": weird_entry["display_name"],
            "no_overwrite_local_existing_target_refused": no_overwrite_refused,
            "leftover_part_files": 0,
            "connections_closed": True,
        }
    finally:
        try:
            client.close()
        except Exception:
            pass
        if sshd.poll() is None:
            sshd.terminate()
            try:
                sshd.wait(timeout=10)
            except subprocess.TimeoutExpired:
                sshd.kill()
                sshd.wait(timeout=5)
        log_file.close()

    time.sleep(0.5)
    stray = []
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        try:
            cmd = (proc / "cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace")
        except OSError:
            continue
        if str(cfg) in cmd or "/usr/lib/openssh/sftp-server" in cmd:
            try:
                if Path(f"/proc/{proc.name}/stat").read_text().split(") ", 1)[1].split()[0] != "Z":
                    stray.append((proc.name, cmd))
            except OSError:
                pass
    assert not stray, f"Leftover sshd/sftp-server processes: {stray}"

    result["sshd_stopped_exit_code"] = sshd.returncode
    result["leftover_server_processes"] = 0
    json.dump(result, sys.stdout, ensure_ascii=False, indent=2, sort_keys=True)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
