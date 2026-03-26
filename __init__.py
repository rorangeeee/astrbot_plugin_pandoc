"""
Pandoc Document Conversion Plugin for AstrBot

Usage:
    /pandoc <TARGET_TYPE> - Start conversion mode, receive file for 30 seconds
    Example: /pandoc pdf, /pandoc html, /pandoc markdown

Supported target types include: pdf, html, markdown, docx, latex, epub, and more.
"""

import asyncio
import os
import subprocess
import uuid
from typing import Optional

from astrbot.api import star
from astrbot.api.event import AstrMessageEvent, filter as star_filter
from astrbot.core.message.components import File, Plain
from astrbot.core.message.message_event_result import MessageChain, MessageEventResult
from astrbot.core.utils.astrbot_path import get_astrbot_data_path


# In-memory storage for pending conversions: {unified_msg_origin: {"target_type": str, "timeout_task": task}}
_pending_conversions: dict[str, dict] = {}


def _cancel_timeout(umo: str) -> None:
    """Cancel any pending timeout task for a user."""
    if umo in _pending_conversions and "timeout_task" in _pending_conversions[umo]:
        _pending_conversions[umo]["timeout_task"].cancel()
        del _pending_conversions[umo]["timeout_task"]


def _cleanup_pending(umo: str) -> None:
    """Clean up pending conversion state for a user."""
    if umo in _pending_conversions and "timeout_task" in _pending_conversions[umo]:
        _pending_conversions[umo]["timeout_task"].cancel()
    _pending_conversions.pop(umo, None)


def _get_output_filename(input_path: str, target_type: str) -> str:
    """Generate output filename based on input filename and target type."""
    base, _ = os.path.splitext(input_path)
    return f"{base}.{target_type}"


async def _run_pandoc(input_path: str, output_path: str, target_type: str, pandoc_path: str = "pandoc") -> tuple[bool, str]:
    """
    Run pandoc command to convert file.
    Returns (success, error_message).
    """
    pandoc_cmd = pandoc_path if pandoc_path else "pandoc"
    if not pandoc_cmd:
        pandoc_cmd = "pandoc"

    try:
        # Check if pandoc is installed
        result = subprocess.run(
            [pandoc_cmd, "--version"],
            capture_output=True,
            text=True,
            timeout=10
        )
        if result.returncode != 0:
            return False, "Pandoc is not installed or not in PATH"
    except FileNotFoundError:
        return False, "Pandoc is not installed. Please install pandoc first."
    except subprocess.TimeoutExpired:
        return False, "Timeout checking pandoc installation"

    try:
        # Build pandoc command
        cmd = [pandoc_cmd, input_path, "-o", output_path]

        # Add format-specific options for pdf output
        if target_type == "pdf":
            cmd.insert(1, "-t")
            cmd.insert(2, "pdf")

        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=60  # 60 second timeout for conversion
        )

        if result.returncode == 0:
            return True, ""
        else:
            return False, result.stderr or "Pandoc conversion failed"

    except subprocess.TimeoutExpired:
        return False, "Pandoc conversion timed out (60s)"
    except Exception as e:
        return False, f"Conversion error: {str(e)}"


class PandocPlugin(star.Star):
    """Pandoc document conversion plugin."""

    author: str = "Rorange"
    name: str = "astrbot_plugin_pandoc"

    def __init__(self, context: star.Context, config: Optional[dict] = None) -> None:
        super().__init__(context)
        self.plugin_data_dir = os.path.join(get_astrbot_data_path(), "plugins", "pandoc")
        os.makedirs(self.plugin_data_dir, exist_ok=True)

        # Load configuration
        self.config = config or {}
        self.pandoc_path = self.config.get("pandoc_path", "") or "pandoc"
        self.wait_timeout = int(self.config.get("wait_timeout", 30))

    @star_filter.command("pandoc", priority=10)
    async def pandoc_command(self, event: AstrMessageEvent, target_type: str = "") -> None:
        """
        Start pandoc conversion mode.
        Usage: /pandoc <TARGET_TYPE>
        Example: /pandoc pdf

        This handler has higher priority (10) to ensure it runs first for command messages.
        """
        umo = event.unified_msg_origin

        if not target_type:
            await event.send(MessageChain([Plain(
                "Usage: /pandoc <TARGET_TYPE>\n"
                "Example: /pandoc pdf\n\n"
                "Supported types: pdf, html, markdown, docx, latex, epub, and more."
            )]))
            return

        # Cancel any existing pending conversion for this user
        _cleanup_pending(umo)

        # Create timeout coroutine
        async def _timeout_coro():
            await asyncio.sleep(self.wait_timeout)
            if umo in _pending_conversions and _pending_conversions[umo].get("target_type") == target_type.lower():
                _cleanup_pending(umo)
                try:
                    await self.context.send_message(
                        event.session,
                        MessageChain([Plain(f"Conversion timeout ({self.wait_timeout}s). Please use /pandoc again to retry.")])
                    )
                except Exception:
                    pass

        timeout_task = asyncio.create_task(_timeout_coro())
        _pending_conversions[umo] = {
            "target_type": target_type.lower(),
            "timeout_task": timeout_task,
        }

        await event.send(MessageChain([
            Plain(f"Ready to convert to {target_type.upper()}. Please send the file within {self.wait_timeout} seconds.")
        ]))

        # Stop event propagation so other handlers don't process this message
        event.stop_event()

    @star_filter.regex(".*", priority=0)
    async def pandoc_file_handler(self, event: AstrMessageEvent) -> None:
        """
        Handle file messages for pending conversions.
        This handler uses regex ".*" to catch all messages, but only processes
        them if there's a pending conversion for this user AND the message contains a file.

        This handler has lower priority (0) so it runs after the command handler.
        """
        umo = event.unified_msg_origin

        # Only process if there's a pending conversion for this user
        if umo not in _pending_conversions:
            return

        # Check if message contains a file
        messages = event.get_messages() or []

        # Look for file component
        file_component: Optional[File] = None
        for msg in messages:
            if isinstance(msg, File):
                file_component = msg
                break

        # If no file, don't process (let other handlers handle it)
        if not file_component:
            return

        # There's a pending conversion and a file - process it
        target_type = _pending_conversions[umo]["target_type"]

        # Cancel the timeout task
        _cancel_timeout(umo)

        # Get file path
        file_path = await file_component.get_file()
        if not file_path or not os.path.exists(file_path):
            await event.send(MessageChain([Plain("Failed to retrieve file. Please try again.")]))
            _cleanup_pending(umo)
            event.stop_event()
            return

        original_filename = file_component.name or os.path.basename(file_path)

        await event.send(MessageChain([Plain(f"Converting {original_filename} to {target_type.upper()}...")]))

        # Create temp directory for output
        temp_dir = os.path.join(self.plugin_data_dir, "temp")
        os.makedirs(temp_dir, exist_ok=True)

        # Generate output filename
        output_filename = _get_output_filename(original_filename, target_type)
        output_path = os.path.join(temp_dir, f"{uuid.uuid4().hex[:8]}_{output_filename}")

        # Run pandoc conversion with configured pandoc path
        success, error_msg = await _run_pandoc(file_path, output_path, target_type, self.pandoc_path)

        # Clean up pending state
        _cleanup_pending(umo)

        if success:
            # Send the converted file
            try:
                await self.context.send_message(
                    event.session,
                    MessageChain([Plain(f"Conversion complete: {output_filename}")])
                )
                # Send file
                result = MessageEventResult()
                result.chain.append(File(name=output_filename, file_=output_path))
                await self.context.send_message(event.session, result)
            except Exception as e:
                await event.send(MessageChain([Plain(f"Failed to send converted file: {str(e)}")]))
        else:
            await event.send(MessageChain([Plain(f"Conversion failed: {error_msg}")]))

        # Clean up temp output file after a delay
        asyncio.create_task(_cleanup_temp_file(output_path))

        event.stop_event()

    async def terminate(self) -> None:
        """Clean up when plugin is disabled."""
        # Cancel all pending timeout tasks
        for umo in list(_pending_conversions.keys()):
            _cleanup_pending(umo)
        _pending_conversions.clear()


async def _cleanup_temp_file(path: str) -> None:
    """Clean up temporary file after a delay."""
    await asyncio.sleep(60)  # Wait 60 seconds before deleting
    try:
        if os.path.exists(path):
            os.remove(path)
    except Exception:
        pass
