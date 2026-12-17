"""Test-session defaults."""
import os

# Tile routers check every returned route against the package (design 7.5 runtime check, allowed.PathGuard);
# production samples. A test can still pass `path_check=` explicitly.
os.environ.setdefault("OPENNAV_PATH_CHECK", "all")
