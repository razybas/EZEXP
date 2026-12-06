import sys

sys.path.insert(0, r"D:\exp\ezexp")
from ezexp.settings_store import get_vaults, set_vaults  # noqa: E402

set_vaults([r"G:\My Drive\obsidian"])
print("vaults restored:", get_vaults(), flush=True)
