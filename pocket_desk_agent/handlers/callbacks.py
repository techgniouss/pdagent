"""Inline button callback handlers."""

import logging
import os
import secrets
import sys
import asyncio
import time
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from pocket_desk_agent.gemini_actions import handle_gemini_confirmation_callback
from pocket_desk_agent.handlers.antigravity import (
    launch_browser,
    launch_claude_cli,
    open_folder_in_antigravity,
)
from pocket_desk_agent.handlers.system import perform_system_shutdown, perform_system_sleep
from pocket_desk_agent.confirmations import is_confirm_callback, parse_confirm_callback
from pocket_desk_agent.scheduler_registry import ScheduledTask, get_scheduler_registry
from pocket_desk_agent.scheduling_utils import local_now, parse_iso_datetime
from pocket_desk_agent.handlers._shared import (
    recording_sessions,
    folder_lists,
    run_beside,
    upload_offers,
    window_lists,
    app_selection_options,
    app_forceclose_options,
    build_monitor_state,
    build_screenshot_tasks,
)

logger = logging.getLogger(__name__)

# Telegram caps callback_data at 64 bytes, which a Dropbox path easily exceeds,
# so the delete button carries a short token that maps back to the path here.
_dropbox_delete_requests: dict[str, tuple[int, str]] = {}
_DROPBOX_DELETE_MAX_PENDING = 50


def _parse_app_selection_callback_data(data: str) -> tuple[str | None, str | None, int | None]:
    """Parse app-selection callback payloads, supporting legacy payloads."""
    parts = data.split("_", 3)
    if len(parts) == 4:
        _, request_id, action, raw_index = parts
    elif len(parts) == 3:
        request_id = None
        _, action, raw_index = parts
    else:
        return None, None, None

    try:
        selection = int(raw_index)
    except (TypeError, ValueError):
        return None, None, None
    return request_id, action, selection


async def button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle button callbacks for confirmations."""
    query = update.callback_query
    if not query or not query.data:
        return

    try:
        await query.answer()
    except TelegramError as exc:
        # Telegram forgets a tap after a while (the PC slept, no network). The
        # answer only stops the button's spinner, so do what was asked anyway.
        logger.info("Couldn't answer a button tap: %s", exc)

    if await handle_gemini_confirmation_callback(update, context):
        return

    from pocket_desk_agent.handlers.desktop_apps import handle_appbutton_callback
    from pocket_desk_agent.handlers.menu import handle_menu_callback

    if await handle_menu_callback(update, context):
        return

    from pocket_desk_agent.handlers.guide import handle_guide_callback

    if await handle_guide_callback(update, context):
        return

    from pocket_desk_agent.handlers.setup import handle_setup_callback

    if await handle_setup_callback(update, context):
        return
    if await handle_appbutton_callback(update, context):
        return

    from pocket_desk_agent.handlers.ai_models import handle_aimodel_callback

    if await handle_aimodel_callback(update, context):
        return

    from pocket_desk_agent.handlers.pc_tools import handle_pc_callback
    from pocket_desk_agent.handlers.screen_agents import handle_sag_callback

    if await handle_pc_callback(update, context):
        return
    if await handle_sag_callback(update, context):
        return

    from pocket_desk_agent.handlers.remote import handle_remote_callback

    if await handle_remote_callback(update, context):
        return

    from pocket_desk_agent.integrations.approvals import handle_approval_callback
    from pocket_desk_agent.handlers.agents import handle_agent_callback

    if await handle_approval_callback(update, context):
        return
    if await handle_agent_callback(update, context):
        return

    from pocket_desk_agent.handlers.recipe_buttons import handle_recipe_callback

    if await handle_recipe_callback(update, context):
        return

    from pocket_desk_agent.handlers.list_buttons import handle_list_callback

    if await handle_list_callback(update, context):
        return

    if query.data.startswith("appselect_"):
        user_id = update.effective_user.id
        request_id, action, selection = _parse_app_selection_callback_data(query.data)
        if not action or selection is None:
            await query.edit_message_text("Invalid app selection. Please run the command again.")
            return

        state = app_selection_options.get(user_id, {})
        if state.get("request_id") != request_id:
            await query.edit_message_text("That app selection expired. Please run the command again.")
            return
        app_id = state.get("entries", {}).get(selection)
        if not app_id or state.get("action") != action:
            await query.edit_message_text("That app selection expired. Please run the command again.")
            return

        from pocket_desk_agent.app_catalog import get_app_entry_by_id
        from pocket_desk_agent.app_control import close_desktop_app, launch_desktop_app

        entry = await asyncio.to_thread(get_app_entry_by_id, app_id)
        if not entry:
            await query.edit_message_text("That app could not be found anymore. Please search again.")
            return

        if action == "open":
            success, message = await asyncio.to_thread(launch_desktop_app, entry)
            await query.edit_message_text(message)
            if success:
                app_selection_options.pop(user_id, None)
            return

        close_result = await asyncio.to_thread(close_desktop_app, entry, force=False)
        if close_result.requires_force:
            app_selection_options.pop(user_id, None)
            from pocket_desk_agent.handlers.system import offer_force_close

            keyboard = offer_force_close(user_id, entry.app_id)
            await query.edit_message_text(
                f"{close_result.message}\n\n"
                "Tap below to force close the remaining process.",
                reply_markup=keyboard,
            )
            return

        app_selection_options.pop(user_id, None)
        await query.edit_message_text(close_result.message)
        return

    if query.data.startswith("appforceclose"):
        user_id = update.effective_user.id
        state = app_forceclose_options.get(user_id, {})
        app_id = state.get("app_id")
        if not app_id or state.get("token") != query.data.partition(":")[2]:
            await query.edit_message_text("The force-close request expired. Run /closeapp again.")
            return

        from pocket_desk_agent.app_catalog import get_app_entry_by_id
        from pocket_desk_agent.app_control import close_desktop_app

        entry = await asyncio.to_thread(get_app_entry_by_id, app_id)
        if not entry:
            await query.edit_message_text("That app could not be found anymore. Run /closeapp again.")
            return

        result = await asyncio.to_thread(close_desktop_app, entry, force=True)
        app_forceclose_options.pop(user_id, None)
        await query.edit_message_text(result.message)
        return

    if is_confirm_callback(query.data):
        action, approved, error = parse_confirm_callback(query.data, update.effective_user.id)
        if action is None:
            # The query was already answered above, so say it in the message.
            await query.edit_message_text(error)
            return
        if not approved:
            cancelled = {
                "stopbot": "Bot stop cancelled. Bot is still running.",
                "shutdown": "Shutdown cancelled. Laptop is still running.",
                "sleep": "Sleep cancelled. The PC stays awake.",
                "restart": "Restart cancelled.",
            }
            await query.edit_message_text(cancelled.get(action, "Cancelled."))
            return
        if action == "sleep":
            await query.edit_message_text("💤 Putting the PC to sleep. The bot will be back when the PC wakes up.")
            await asyncio.sleep(1)
            try:
                perform_system_sleep()
            except Exception as e:
                logger.error(f"Sleep failed: {e}")
                await context.bot.send_message(chat_id=query.message.chat_id, text=f"Sleep failed: {e}")
            return
        if action == "restart":
            from pocket_desk_agent.async_utils import spawn_background_task
            from pocket_desk_agent.updater import restart_bot_after_delay

            await query.edit_message_text("♻️ Restarting the bot…")
            spawn_background_task(restart_bot_after_delay(bot=context.bot, chat_id=query.message.chat_id))
            return
        # stopbot / shutdown continue into the existing branches below.
        query_data = f"confirm_{action}"
    elif query.data in {"confirm_stopbot", "confirm_shutdown"}:
        # Buttons from before one-time confirmations: never act on them.
        await query.edit_message_text("This confirmation expired. Run the command again.")
        return
    else:
        query_data = query.data

    if query_data == "confirm_stopbot":
        await query.edit_message_text("Stopping bot... Goodbye!")
        logger.info("Bot stop requested via Telegram command")
        # Give time for message to send
        await asyncio.sleep(1)
        # Stop the bot gracefully via the application's shutdown mechanism
        asyncio.get_running_loop().call_soon(lambda: sys.exit(0))

    elif query_data == "cancel_stopbot":
        await query.edit_message_text("Bot stop cancelled. Bot is still running.")

    elif query_data == "confirm_shutdown":
        await query.edit_message_text("Shutting down laptop... Goodbye!")
        logger.info("Laptop shutdown requested via Telegram command")
        # Give time for message to send
        await asyncio.sleep(1)

        try:
            perform_system_shutdown()
        except Exception as e:
            logger.error(f"Shutdown failed: {e}")
            # Try to notify user if possible (though connection might be lost)
            try:
                await context.bot.send_message(
                    chat_id=query.message.chat_id, text=f"Shutdown failed: {str(e)}"
                )
            except Exception:
                pass

    elif query.data == "cancel_shutdown":
        await query.edit_message_text("Shutdown cancelled. Laptop is still running.")

    elif query.data.startswith("confirm_sched_shutdown:"):
        try:
            _, raw_user_id, raw_execute_at = query.data.split(":", 2)
            requester_id = int(raw_user_id)
        except (ValueError, TypeError):
            await query.edit_message_text(
                "Invalid shutdown schedule confirmation payload. Please run /scheduleshutdown again."
            )
            return
        if update.effective_user.id != requester_id:
            await context.bot.send_message(
                chat_id=query.message.chat_id, text="Only the user who requested this can confirm."
            )
            return

        execute_at = parse_iso_datetime(raw_execute_at)
        if not execute_at:
            await query.edit_message_text(
                "Could not parse the scheduled time. Please run /scheduleshutdown again."
            )
            return

        if execute_at <= local_now():
            await query.edit_message_text(
                f"That time has passed ({execute_at.strftime('%Y-%m-%d %H:%M')}), so nothing was scheduled. "
                "Run /scheduleshutdown again."
            )
            return
        if any(
            pending.get("task_type") == "system_shutdown"
            and pending.get("user_id") == requester_id
            and parse_iso_datetime(pending.get("execute_at")) == execute_at
            for pending in get_scheduler_registry().get_all_pending()
        ):
            return  # tapped twice

        task = ScheduledTask(
            id=f"shutdown_{int(time.time() * 1000)}",
            user_id=requester_id,
            command="system_shutdown",
            execute_at=execute_at.isoformat(),
            task_type="system_shutdown",
        )
        get_scheduler_registry().add_task(task)

        await query.edit_message_text(
            "Shutdown schedule saved.\n\n"
            f"Runs at: {execute_at.strftime('%Y-%m-%d %H:%M:%S')}\n"
            f"Task ID: {task.id}\n\n"
            "Cancel it any time with /cancelschedule <task_id>."
        )
        logger.info(
            "Scheduled shutdown task %s for user %s at %s",
            task.id,
            requester_id,
            execute_at.isoformat(),
        )

    elif query.data.startswith("cancel_sched_shutdown:"):
        try:
            _, raw_user_id, _ = query.data.split(":", 2)
            requester_id = int(raw_user_id)
        except (ValueError, TypeError):
            await query.edit_message_text(
                "Invalid shutdown schedule cancellation payload. Please run /scheduleshutdown again."
            )
            return
        if update.effective_user.id != requester_id:
            await context.bot.send_message(
                chat_id=query.message.chat_id, text="Only the user who requested this can cancel."
            )
            return
        await query.edit_message_text(
            "Shutdown schedule request cancelled. No task was created."
        )

    # Handle smartclick selections
    elif query.data.startswith("smartclick_"):
        if query.data == "smartclick_cancel":
            await query.edit_message_caption(
                caption="Smart click cancelled.", reply_markup=None
            )
            logger.info("Smart click cancelled by user")
        else:
            # Parse callback data: smartclick_{index}_{x}_{y}
            try:
                parts = query.data.split("_")
                if len(parts) == 4:
                    index = int(parts[1])
                    x = int(parts[2])
                    y = int(parts[3])

                    # Perform the click
                    import pyautogui

                    pyautogui.click(x, y)

                    await query.edit_message_caption(
                        caption=f"Clicked occurrence {index} at ({x}, {y})",
                        reply_markup=None,
                    )
                    logger.info(f"Smart click executed at ({x}, {y})")
                else:
                    await query.edit_message_caption(caption="That button is out of date. Run /smartclick again.", reply_markup=None)
            except Exception as e:
                await query.edit_message_caption(caption=f"Click failed: {str(e)[:800]}", reply_markup=None)
                logger.error(f"Error in smartclick callback: {e}", exc_info=True)

    elif query.data.startswith("windowfocus_"):
        user_id = update.effective_user.id
        raw_index, _, list_id = query.data.replace("windowfocus_", "").partition("_")
        selected = window_lists.item(user_id, list_id, raw_index)
        selection = int(raw_index) + 1 if raw_index.isdigit() else 0
        if not selected:
            await query.edit_message_text("Selection expired. Run /windows again.")
            return

        try:
            from pocket_desk_agent.window_utils import activate_window

            if activate_window(selected["handle"]):
                await query.edit_message_text(
                    f"Activated window {selection}: {selected['title']}"
                )
                logger.info(
                    "Activated window %s for user %s from callback: %s",
                    selection,
                    user_id,
                    selected["title"],
                )
            else:
                await query.edit_message_text(
                    "That window could not be activated. It may have been closed. Run /windows again."
                )
        except Exception as e:
            await query.edit_message_text(f"Window activation failed: {str(e)}")
            logger.error(f"Error in windowfocus callback: {e}", exc_info=True)

    # Handle large file upload choices
    elif query.data.startswith("upload_tempfile_") or query.data.startswith(
        "upload_dropbox_"
    ):
        # An upload can take minutes; the bot goes on beside it.
        run_beside(update, context, "upload", "files", lambda: handle_upload_choice(update, context, query))

    # Handle Dropbox file deletion
    elif query.data.startswith("delete_dropbox_"):
        await handle_dropbox_delete(update, context, query)

    # Handle command overwrite confirmation
    elif query.data.startswith("overwrite_cmd_"):
        command_name = query.data.replace("overwrite_cmd_", "")
        user_id = update.effective_user.id

        if user_id in recording_sessions:
            await query.edit_message_text(
                f"You're still recording '{recording_sessions[user_id]['command_name']}'. "
                "Send /done or /cancelrecord first."
            )
            return

        # Initialize recording session - include all required fields so
        # record_action_if_active never hits a KeyError on 'started_at' / 'scheduled_at'
        recording_sessions[user_id] = {
            "command_name": command_name,
            "actions": [],
            "started_at": time.time(),
            "scheduled_at": None,
        }

        await query.edit_message_text(
            f"Recording command: {command_name}\n\n"
            "Send automation commands to add to the sequence:\n"
            "- /hotkey <keys> [text]\n"
            "- /clipboard <text>\n"
            "- /findtext <text>\n"
            "- /smartclick <text>\n"
            "- /pasteenter\n"
            "- /typeenter <text>\n\n"
            "When done: /done\n"
            "To cancel: /cancelrecord"
        )
        logger.info(
            f"Started recording session (overwrite) for user {user_id}, command: {command_name}"
        )

    elif query.data == "cancel_overwrite":
        await query.edit_message_text("Cancelled. Command was not overwritten.")

    # Handle command deletion confirmation
    elif query.data.startswith("delete_cmd_"):
        command_name = query.data.replace("delete_cmd_", "")

        from pocket_desk_agent.command_registry import get_registry

        registry = get_registry()

        success = registry.delete_command(command_name)

        if success:
            await query.edit_message_text(
                f"Command '{command_name}' deleted successfully."
            )
            logger.info(f"Deleted command: {command_name}")
        else:
            await query.edit_message_text(
                f"Failed to delete command '{command_name}'.\n"
                "Check bot logs for details."
            )
            logger.error(f"Failed to delete command: {command_name}")

    elif query.data == "cancel_delete":
        await query.edit_message_text("Cancelled. Command was not deleted.")

    # Handle logout confirmation and new login selections
    elif query.data in ("confirm_logout", "cancel_logout") or query.data.startswith(
        "login:"
    ):
        # Delegate to the newly consolidated auth callback handler
        from pocket_desk_agent.handlers.auth import login_button_callback

        await login_button_callback(update, context)

    # Handle Claude CLI selection
    elif query.data.startswith("claudecli_"):
        user_id = update.effective_user.id
        try:
            raw_index, _, list_id = query.data.replace("claudecli_", "").partition("_")
            choice = folder_lists.item(user_id, list_id, raw_index)
            if not choice:
                await query.edit_message_text("This list expired. Run /claudecli again.")
                return
            folder_path, initial_prompt = choice

            await query.edit_message_text(
                f"Opening Claude CLI in `{folder_path}`...", parse_mode="Markdown"
            )
            success, message = launch_claude_cli(folder_path, initial_prompt)
            await context.bot.send_message(
                chat_id=query.message.chat_id,
                text=message,
                parse_mode="Markdown",
            )
            if success:
                folder_lists.drop(list_id)
        except Exception as e:
            logger.error(f"Error handling claudecli callback: {e}", exc_info=True)
            await context.bot.send_message(chat_id=query.message.chat_id, text=f"Error: {str(e)}")

    # Handle open folder selection
    elif query.data.startswith("openfolder_"):
        user_id = update.effective_user.id
        try:
            raw_index, _, list_id = query.data.replace("openfolder_", "").partition("_")
            folder_path = folder_lists.item(user_id, list_id, raw_index)
            if not folder_path:
                await query.edit_message_text("This list expired. Run /antigravityopenfolder again.")
                return

            await query.edit_message_text(
                f"Opening `{folder_path}` in Antigravity...", parse_mode="Markdown"
            )
            success, message = await asyncio.to_thread(open_folder_in_antigravity, folder_path)
            await context.bot.send_message(
                chat_id=query.message.chat_id,
                text=message,
                parse_mode="Markdown",
            )
            if success:
                folder_lists.drop(list_id)

        except Exception as e:
            await context.bot.send_message(chat_id=query.message.chat_id, text=f"Error: {str(e)}")
            logger.error(f"Error in openfolder callback: {e}", exc_info=True)

    # Handle cloudflared auto-install approval from /remote
    elif query.data in ("install_cf_yes", "install_cf_no"):
        from pocket_desk_agent.handlers.remote import (
            handle_install_cloudflared_callback,
        )

        await handle_install_cloudflared_callback(update, context)

    # Handle build screenshot confirmation (Yes/No)
    elif query.data.startswith("build_screenshot_yes_") or query.data.startswith(
        "build_screenshot_no_"
    ):
        try:
            request_key = query.data.rsplit("_", 1)[-1]
        except IndexError:
            await query.edit_message_text("Invalid build screenshot payload.")
            return

        from pocket_desk_agent.handlers.build import (
            monitor_build_window,
            resolve_build_monitor_request,
        )

        state_key, state = resolve_build_monitor_request(request_key)
        if not state:
            await query.edit_message_text(
                "Build monitor state expired. Start a new build to enable screenshots."
            )
            return

        callback_user_id = (
            query.from_user.id
            if getattr(query, "from_user", None)
            else getattr(update.effective_user, "id", None)
        )
        if callback_user_id != state.get("user_id"):
            await query.edit_message_text("This confirmation is for another user.")
            return

        user_id = state["user_id"]

        if query.data.startswith("build_screenshot_yes_"):
            build_monitor_state.pop(state_key, None)

            # Cancel any existing monitor for this user before starting a new one
            old_task = build_screenshot_tasks.get(user_id)
            if old_task and not old_task.done():
                old_task.cancel()
                try:
                    await old_task
                except asyncio.CancelledError:
                    pass
                except Exception as exc:
                    logger.warning(
                        "Cancelled stale build screenshot task for user %s with %s",
                        user_id,
                        exc,
                    )

            task = asyncio.create_task(
                monitor_build_window(
                    context.bot,
                    state["chat_id"],
                    state["user_id"],
                    state["window_title"],
                    state["repo_path"],
                    state["build_type"],
                )
            )
            build_screenshot_tasks[user_id] = task
            await query.edit_message_text(
                "📸 Screenshot monitoring started! I'll send a full-screen capture every minute.\n"
                "Keep the Command Prompt window visible for the best view.\n\n"
                "Use /stopbuildscreenshot to stop at any time."
            )
        else:
            build_monitor_state.pop(state_key, None)
            await query.edit_message_text(
                "No problem! Use /getapk when the build finishes."
            )

    # Handle browser open selection
    elif query.data.startswith("browser_"):
        browser_key = query.data.replace("browser_", "")
        success, message = launch_browser(browser_key)
        await query.edit_message_text(message)
        if not success:
            logger.warning("Browser callback failed for %s: %s", browser_key, message)

    # Handle /approvedirs reset confirmation
    elif query.data == "confirm_approvedirs_reset":
        from pathlib import Path

        from pocket_desk_agent.handlers.filesystem import (
            apply_approved_dirs,
            approvedirs_list_text,
        )

        apply_approved_dirs([Path.home()])
        await query.edit_message_text(f"✅ Reset to home directory.\n\n{approvedirs_list_text()}")

    elif query.data == "cancel_approvedirs_reset":
        await query.edit_message_text("Reset cancelled. Approved directories unchanged.")


async def handle_dropbox_delete(
    update: Update, context: ContextTypes.DEFAULT_TYPE, query
):
    """Handle Dropbox file deletion request."""
    try:
        # Callback data: delete_dropbox_{token}
        token = query.data[len("delete_dropbox_"):]
        request = _dropbox_delete_requests.pop(token, None)
        if request is None:
            await query.edit_message_text(
                "This delete request expired. Delete the file from the Dropbox app."
            )
            return
        owner_id, dropbox_path = request
        if update.effective_user and update.effective_user.id != owner_id:
            _dropbox_delete_requests[token] = request
            await context.bot.send_message(
                chat_id=query.message.chat_id, text="This request belongs to a different user."
            )
            return

        await query.edit_message_text(
            f"Deleting file from Dropbox...\n\n"
            f"File: {os.path.basename(dropbox_path)}"
        )

        # Delete from Dropbox
        result = await asyncio.to_thread(delete_from_dropbox, dropbox_path)

        if result["success"]:
            await context.bot.send_message(
                chat_id=query.message.chat_id,
                text=f"File deleted from Dropbox successfully!\n\n"
                f"File: {os.path.basename(dropbox_path)}",
            )
            logger.info(f"Deleted file from Dropbox: {dropbox_path}")
        else:
            await context.bot.send_message(
                chat_id=query.message.chat_id,
                text=f"Failed to delete file from Dropbox:\n{result['error']}\n\n"
                f"You can delete it manually from the Dropbox app.",
            )
            logger.error(f"Failed to delete from Dropbox: {result['error']}")

    except Exception as e:
        logger.error(f"Error in handle_dropbox_delete: {e}")
        await context.bot.send_message(
            chat_id=query.message.chat_id, text=f"Error: {str(e)}"
        )


def delete_from_dropbox(dropbox_path: str) -> dict:
    """
    Delete file from Dropbox.

    Returns:
        dict with 'success' and 'error' keys
    """
    try:
        import dropbox
        from dropbox.exceptions import AuthError, ApiError
    except ImportError:
        return {
            "success": False,
            "error": "Dropbox library not installed. Run: pip install dropbox",
        }

    try:
        logger.info(f"Deleting from Dropbox: {dropbox_path}")

        access_token = os.getenv("DROPBOX_ACCESS_TOKEN")
        if not access_token or access_token == "your_dropbox_access_token_here":
            return {"success": False, "error": "Dropbox not configured"}

        dbx = dropbox.Dropbox(access_token)

        try:
            dbx.files_delete_v2(dropbox_path)
            logger.info(f"Successfully deleted: {dropbox_path}")
            return {"success": True}
        except ApiError as e:
            err_str = str(e)
            if "not_found" in err_str or "path/not_found" in err_str:
                return {
                    "success": False,
                    "error": "File not found (may have already been deleted)",
                }
            return {"success": False, "error": f"ApiError: {err_str}"}

    except AuthError as e:
        logger.error(f"Dropbox auth error during delete: {e}")
        return {"success": False, "error": f"Authentication error: {str(e)}"}
    except Exception as e:
        logger.error(f"Dropbox delete exception: {type(e).__name__}: {str(e)}")
        return {"success": False, "error": f"{type(e).__name__}: {str(e)}"}


async def handle_upload_choice(
    update: Update, context: ContextTypes.DEFAULT_TYPE, query
):
    """Handle user's choice for large file upload."""
    try:
        user_id = update.effective_user.id

        # Which file this message is about: "upload_<service>_<offer id>"
        offer_id = query.data.rsplit("_", 1)[-1]
        offer = upload_offers.item(user_id, offer_id, "0")
        if offer is None:
            await query.edit_message_text(
                "This upload choice expired (10 minutes). Ask for the file again."
            )
            return

        file_path = offer["file_path"]
        file_size_mb = offer["file_size_mb"]
        file_kind = offer.get("file_kind", "APK")
        file_kind_lower = str(file_kind).lower()

        from pocket_desk_agent.handlers.build import TEMPFILE_MAX_MB

        # Said before the buttons go away, so the other service can still be picked.
        if query.data.startswith("upload_tempfile_") and file_size_mb > TEMPFILE_MAX_MB:
            await context.bot.send_message(
                chat_id=query.message.chat_id,
                text=f"TempFile.org takes files up to {TEMPFILE_MAX_MB} MB, and this one has {file_size_mb:.0f} MB. "
                "Tap Dropbox above instead.",
            )
            return
        upload_offers.drop(offer_id)

        # Determine which service was chosen
        if query.data.startswith("upload_tempfile_"):
            service = "tempfile"
            service_name = "TempFile.org"
            await query.edit_message_text(
                f"Starting TempFile.org upload...\n\n"
                f"Uploading {file_size_mb:.2f} MB..."
            )
        elif query.data.startswith("upload_dropbox_"):
            service = "dropbox"
            service_name = "Dropbox"
            await query.edit_message_text(
                f"Starting Dropbox upload...\n\n"
                f"Uploading {file_size_mb:.2f} MB...\n"
                f"This may take a few minutes for large files..."
            )
        else:
            await query.edit_message_text("Unknown upload service")
            return

        # Upload file
        from pocket_desk_agent.handlers.build import upload_large_file

        upload_result = await asyncio.to_thread(upload_large_file, file_path, service)

        if upload_result["success"]:
            service_used = upload_result.get("service", service_name)
            expiry = upload_result.get("expiry", "Unknown")

            message_text = (
                f"Upload successful!\n\n"
                f"Download your {file_kind_lower}:\n{upload_result['link']}\n\n"
                f"Service: {service_used}\n"
                f"Expires: {expiry}\n"
            )

            if file_kind_lower.startswith("apk"):
                message_text += (
                    "\nTip: Open the link on your Android device to install directly!\n"
                )

            message_text += f"\nLocal path (if needed):\n{file_path}"

            # Add delete button for Dropbox uploads
            if service == "dropbox":
                # Store dropbox file path for deletion
                dropbox_file_path = f"/{os.path.basename(file_path)}"
                delete_token = secrets.token_hex(6)
                if len(_dropbox_delete_requests) >= _DROPBOX_DELETE_MAX_PENDING:
                    _dropbox_delete_requests.pop(next(iter(_dropbox_delete_requests)))
                _dropbox_delete_requests[delete_token] = (user_id, dropbox_file_path)

                keyboard = [
                    [
                        InlineKeyboardButton(
                            "Delete from Dropbox",
                            callback_data=f"delete_dropbox_{delete_token}",
                        )
                    ]
                ]
                reply_markup = InlineKeyboardMarkup(keyboard)

                await context.bot.send_message(
                    chat_id=query.message.chat_id,
                    text=message_text,
                    reply_markup=reply_markup,
                )
            else:
                await context.bot.send_message(
                    chat_id=query.message.chat_id, text=message_text
                )

            logger.info(
                "Uploaded large %s to %s: %s (%.2f MB)",
                file_kind_lower,
                service_used,
                file_path,
                file_size_mb,
            )
        else:
            await context.bot.send_message(
                chat_id=query.message.chat_id,
                text=f"Upload failed: {upload_result['error']}\n\n"
                f"File location:\n{file_path}\n\n"
                f"Please retrieve it manually or try another upload method.",
            )
            logger.error(f"Upload to {service_name} failed: {upload_result['error']}")

    except Exception as e:
        logger.error(f"Error in handle_upload_choice: {e}")
        await context.bot.send_message(
            chat_id=query.message.chat_id, text=f"Error: {str(e)}"
        )


# Claude Desktop Automation Commands
