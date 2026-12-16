"""On the server, make sure maintenance commands run as the unprivileged 'app' user, not root.

`fly ssh console` logs in as root. If a command such as manage.py ran as root it would create files in
/data that the app (which runs as 'app') can't read. Scripts call drop_to_app() first: when started as
root on the server it restarts the same command as 'app'. Locally (no 'app' user) it does nothing.
"""
import os
import sys


def drop_to_app():
    if os.name != "posix" or os.geteuid() != 0 or os.getenv("CATALYST_STAY_ROOT") == "1":
        return
    try:
        import pwd
        pw = pwd.getpwnam("app")
    except (ImportError, KeyError):
        return
    env = dict(os.environ, HOME=pw.pw_dir, USER="app", LOGNAME="app")
    os.execvpe("setpriv", ["setpriv", f"--reuid={pw.pw_uid}", f"--regid={pw.pw_gid}", "--init-groups",
                           sys.executable, *sys.argv], env)
