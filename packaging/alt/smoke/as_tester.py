import os
import pwd
import sys

assert os.geteuid() == 0, "as_tester.py must start as container root before dropping privileges"
assert len(sys.argv) >= 2
name = os.environ.get("AS_USER", "tester")
pw = pwd.getpwnam(name)
os.setgroups([])
os.setgid(pw.pw_gid)
os.setuid(pw.pw_uid)
assert os.geteuid() == pw.pw_uid
os.execvp(sys.argv[1], sys.argv[1:])
