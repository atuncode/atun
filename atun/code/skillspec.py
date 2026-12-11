"""The fixed rules of a skill folder, shared by atun/skill.py (loading) and tools/skills.py (the model creating one). No dependencies."""
import re

NAME_RX = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
PERMISSIONS = ("write-files", "run-commands", "network")           # reading project files needs no declaration (the jail and deny rules apply)
MODES = ("instructions", "agent")
