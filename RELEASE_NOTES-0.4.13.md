# Cursor Telegram Bridge 0.4.13

**Security fix. Please update if you run this bridge with an interactive Cursor window.**

- In 0.4.12 and older, the bridge pasted your message and pressed Enter without looking at the screen. If Cursor was showing a permission prompt or a question, or one opened at that moment, the Enter could choose the first option. A command could be approved that nobody approved.
- The bridge now looks at the screen before it pastes and before it presses Enter. If a prompt is open, no key is sent. Your message waits, you get one note that asks you to answer the prompt first, and the message goes in once after the prompt closes.
- It now recognizes a permission prompt without the `Approval 1 of N` line, and question cards. 0.4.12 missed both.
- `CUB_SUBMIT_SCREEN_GUARD=0` goes back to the old behavior.
- Two messages that arrive at the same moment no longer share one paste buffer, so one cannot carry the other's text.

**Cursor's command-line tool is now Grok Build.** [It was renamed on November 30, 2026](https://grok.com/news/cursor-is-now-grok-build). This bridge is for people who still run the old Cursor CLI. It cannot read Grok Build's answers. `setup` and `doctor` now recognize Grok Build and say so; before, they called it Cursor, and your phone got nothing for 15 minutes. With Grok Build, use the [Grok Telegram Bridge](https://github.com/ssamssae/grok-telegram-bridge) or the [Unified Bridge](https://github.com/ssamssae/unified-bridge). This is planned to be the last release of this bridge.

Not covered: a prompt that opens in the short gap between the last look at the screen and the key press.

Validation: the public test suite passes. Tests with 14 saved screens of Cursor CLI 2026.12.04 show no prompt answered by itself. We could not run this version against a live old Cursor CLI, because Cursor's server no longer accepts our old login. In a Grok Build window, 0.4.12 approved an open permission card 0.9 seconds after the next message; 0.4.13 left a permission card and a question card alone. If your messages stay waiting although no prompt is open, set `CUB_SUBMIT_SCREEN_GUARD=0` and open an issue.

This is a GitHub release. It does not upload to PyPI or restart an installed bridge. Replace the files, then restart a running bridge to use 0.4.13.
