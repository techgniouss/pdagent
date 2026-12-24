"""Centralized command registry for the bot."""

from pocket_desk_agent import handlers

# format: (command_name, handler_func, description)
COMMAND_REGISTRY = [
    # Core Bot Commands
    ("start", handlers.start_command, "Initialize the bot"),
    ("menu", handlers.menu_command, "Show the button menu"),
    ("cancel", handlers.cancel_command, "Stop a question the bot is waiting on"),
    ("help", handlers.help_command, "Show help menu"),
    ("status", handlers.status_command, "Check session status"),
    ("settings", handlers.settings_command, "Start with Windows, updates, approval wait, bot log"),
    ("setup", handlers.setup_command, "Finish setting up this PC, step by step"),
    ("sysinfo", handlers.sysinfo_command, "PC health: processor, memory, disks, busiest programs"),
    ("media", handlers.media_command, "Volume, play/pause and lock buttons"),
    ("aiprovider", handlers.aiprovider_command, "View or set AI provider fallback order"),
    ("aimodel", handlers.aimodel_command, "Use OpenAI, Claude, OpenRouter, NVIDIA or your own model"),
    ("login", handlers.login_command, "Get login link"),
    ("authcode", handlers.authcode_command, "Enter auth code"),
    ("checkauth", handlers.checkauth_command, "Check auth status"),
    ("logout", handlers.logout_command, "Sign out"),
    ("setnvidiakey", handlers.setnvidiakey_command, "Set NVIDIA NIM API key (AI fallback)"),
    ("new", handlers.new_command, "Start new chat"),
    ("enhance", handlers.enhance_command, "Enhance prompt"),
    ("sync", handlers.sync_commands_command, "Sync command list with Telegram"),
    ("selftest", handlers.selftest_command, "Run non-GUI functional self-checks"),
    ("update", handlers.update_command, "Upgrade and restart the bot"),
    ("restart", handlers.restart_command, "Restart the bot process"),
    # File System Commands
    ("pwd", handlers.pwd_command, "Current directory"),
    ("cd", handlers.cd_command, "Change directory"),
    ("ls", handlers.ls_command, "List files"),
    ("cat", handlers.cat_command, "View file content"),
    ("getfile", handlers.getfile_command, "Download a file"),
    ("file", handlers.file_command, "New folder, rename, move or delete in this folder"),
    ("find", handlers.find_command, "Search files"),
    ("info", handlers.info_command, "Get file info"),
    ("approvedirs", handlers.approvedirs_command, "View or change approved sandbox directories"),
    # Remote Desktop Commands
    (
        "remote",
        handlers.remote_command,
        "Start live remote desktop (returns HTTPS URL + QR)",
    ),
    # System Control Commands
    ("openapp", handlers.openapp_command, "Open a safe desktop app"),
    ("closeapp", handlers.closeapp_command, "Close a desktop app"),
    ("stopbot", handlers.stopbot_command, "Stop the bot process"),
    ("shutdown", handlers.shutdown_command, "Shutdown the PC"),
    ("sleep", handlers.sleep_command, "Put PC to sleep"),
    ("privacy", handlers.privacy_command, "Blank or wake the display without locking"),
    ("wakeup", handlers.wakeup_command, "Wake the display (can't wake a sleeping PC)"),
    ("battery", handlers.battery_command, "Check battery levels"),
    ("autobattery", handlers.autobattery_command, "Auto-manage charging via smart plug"),
    ("smartplug", handlers.smartplug_command, "Control smart plug manually"),
    ("screenshot", handlers.screenshot_command, "Take a screenshot"),
    ("hotkey", handlers.hotkey_command, "Send keyboard hotkeys"),
    ("windows", handlers.windows_command, "List open application windows"),
    ("focuswindow", handlers.focuswindow_command, "Activate a listed window"),
    ("clipboard", handlers.clipboard_command, "Set PC clipboard"),
    (
        "pasteimage",
        handlers.pasteimage_command,
        "Reply to an image and paste it into active app",
    ),
    ("viewclipboard", handlers.viewclipboard_command, "View PC clipboard"),
    # UI Automation Commands
    ("clicktext", handlers.clicktext_command, "Click text on screen"),
    ("findtext", handlers.findtext_command, "Locate text on screen"),
    ("smartclick", handlers.smartclick_command, "OCR-based smart click"),
    ("pasteenter", handlers.pasteenter_command, "Paste text and press enter"),
    ("typeenter", handlers.typeenter_command, "Type text and press enter"),
    ("scroll", handlers.scroll_command, "Scroll up or down: /scroll up|down [amount]"),
    # Custom Command Recording
    ("savecommand", handlers.savecommand_command, "Start recording custom command"),
    ("done", handlers.done_command, "Finish command recording"),
    ("cancelrecord", handlers.cancelrecord_command, "Cancel recording"),
    ("listcommands", handlers.listcommands_command, "List all custom commands"),
    ("deletecommand", handlers.deletecommand_command, "Remove custom command"),
    # Claude Desktop Commands
    ("claudescreen", handlers.claudescreen_command, "Claude app screenshot"),
    ("openclaude", handlers.openclaude_command, "Open Claude app"),
    ("appbuttons", handlers.appbuttons_command, "Tap a desktop app's buttons (needs agent-desktop)"),
    ("appread", handlers.appread_command, "Read the latest text an app shows (needs agent-desktop)"),
    # Coding agents (each needs its own tool installed; /agents shows which)
    ("agents", handlers.agents_command, "What works with Claude, Codex and Antigravity here"),
    ("appsend", handlers.appsend_command, "Message the Claude, Codex or Antigravity app; reply comes here"),
    ("codex", handlers.codex_command, "Talk to Codex; approvals come as buttons"),
    ("claudecode", handlers.claudecode_command, "Talk to Claude Code; approvals come as buttons"),
    ("agy", handlers.agy_command, "Talk to Antigravity; approvals come as buttons"),
    ("deskdive", handlers.deskdive_command, "Screen control with DeskDive (asks first)"),
    ("freefall", handlers.freefall_command, "Freefall screen agent (optional), each task approved here"),
    ("localdive", handlers.localdive_command, "localdive offline screen agent on Ollama (optional)"),
    ("t3", handlers.t3_command, "Message a T3 Code thread"),
    # Antigravity / VS Code Commands
    ("openantigravity", handlers.openantigravity_command, "Open Antigravity"),
    (
        "openclaudeinvscode",
        handlers.openclaudeinvscode_command,
        "Run Claude Code: Open in VS Code",
    ),
    (
        "claudecli",
        handlers.claudecli_command,
        "Open Claude CLI in folder or from picker",
    ),
    (
        "claudeclisend",
        handlers.claudeclisend_command,
        "Send a prompt to active Claude CLI",
    ),
    (
        "antigravityopenfolder",
        handlers.antigravityopenfolder_command,
        "Open a folder in Antigravity directly or from picker",
    ),
    (
        "openbrowser",
        handlers.openbrowser_command,
        "Open a browser (Edge/Chrome/Firefox/Brave)",
    ),
    # Workflow Commands
    ("build", handlers.build_command, "Start build workflow"),
    ("getapk", handlers.getapk_command, "Download built APK"),
    ("stopbuildscreenshot", handlers.stopbuildscreenshot_command, "Stop build screenshot monitoring"),
    # Scheduling Commands
    ("schedules", handlers.schedules_command, "Scheduled tasks and active watchers"),
    ("watch", handlers.watch_command, "Start or list watchers: /watch [screen|notify|perm|stop]"),
    ("schedule", handlers.schedule_command, "Schedule custom command"),
    (
        "repeatschedule",
        handlers.repeatschedule_command,
        "Repeat a custom command for a duration",
    ),
    (
        "watchperm",
        handlers.watchperm_command,
        "Watch Claude or Antigravity for approval buttons",
    ),
    ("claudeschedule", handlers.claudeschedule_command, "Schedule prompt to Claude"),
    (
        "scheduleshutdown",
        handlers.scheduleshutdown_command,
        "Schedule a one-shot system shutdown",
    ),
    (
        "cancelschedule",
        handlers.cancelschedule_command,
        "Cancel a pending scheduled task",
    ),
    # Workflow Recipe Commands
    ("recipe", handlers.recipe_command, "Workflow recipes: /recipe list|create|add|show|run|delete"),
]

# Old names kept working for one release. They are hidden from the
# Telegram command list and /help, say what replaced them, then run as before.
# Buttons and the merged commands still use them internally.
# format: (old_name, handler_func, replacement)
RETIRED_COMMANDS = [
    ("scrollup", handlers.scrollup_command, "/scroll up"),
    ("scrolldown", handlers.scrolldown_command, "/scroll down"),
    ("watchstatus", handlers.watchstatus_command, "/watch"),
    ("stopscreenwatch", handlers.stopscreenwatch_command, "/watch stop"),
    ("watchscreen", handlers.watchscreen_command, "/watch screen"),
    ("watchnotify", handlers.watchnotify_command, "/watch notify"),
    ("listschedules", handlers.listschedules_command, "/schedules"),
    ("stopremote", handlers.stopremote_command, "/remote stop"),
    ("remoteinfo", handlers.remoteinfo_command, "/remote status"),
    ("pasteimages", handlers.pasteimages_command, "/pasteimage (it pastes the whole album when you reply to one)"),
    ("recipecreate", handlers.recipecreate_command, "/recipe create"),
    ("recipeaddcommand", handlers.recipeaddcommand_command, "/recipe add command"),
    ("recipeaddclaude", handlers.recipeaddclaude_command, "/recipe add claude"),
    ("recipeaddwait", handlers.recipeaddwait_command, "/recipe add wait"),
    ("recipeaddwaittext", handlers.recipeaddwaittext_command, "/recipe add waittext"),
    ("recipeaddnotify", handlers.recipeaddnotify_command, "/recipe add notify"),
    ("recipelist", handlers.recipelist_command, "/recipe list"),
    ("recipeshow", handlers.recipeshow_command, "/recipe show"),
    ("recipedelete", handlers.recipedelete_command, "/recipe delete"),
    ("reciperun", handlers.reciperun_command, "/recipe run"),
]



def find_handler(command: str):
    """The handler for a current or retired command name, or None."""
    for name, handler, _ in COMMAND_REGISTRY:
        if name == command:
            return handler
    for name, handler, _ in RETIRED_COMMANDS:
        if name == command:
            return handler
    return None
