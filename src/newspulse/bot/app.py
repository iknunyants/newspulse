import logging

from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from newspulse.bot.handlers import (
    WAITING_FOR_CHANNEL,
    WAITING_FOR_TOPIC,
    action_callback,
    add_channel_cancel,
    add_channel_entry,
    add_channel_receive,
    add_topic_cancel,
    add_topic_entry,
    add_topic_receive,
    channel_mode_callback,
    channel_remove_callback,
    confirm_add_callback,
    digest_command,
    digest_done_callback,
    digest_hour_callback,
    digest_toggle_callback,
    feedback_callback,
    free_text_handler,
    help_command,
    lang_done_callback,
    lang_toggle_callback,
    languages_command,
    list_channels,
    list_topics,
    pause_topic_callback,
    pause_topic_command,
    remove_channel,
    remove_topic,
    remove_topic_callback,
    resume_topic_callback,
    resume_topic_command,
    show_all_callback,
    sources_command,
    src_done_callback,
    src_toggle_callback,
    start,
    stats_command,
    topic_draft_callback,
)
from newspulse.config import Settings
from newspulse.db.repository import Repository

logger = logging.getLogger(__name__)


async def _error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error("Unhandled exception in bot handler", exc_info=context.error)


def create_app(settings: Settings, repo: Repository) -> Application:
    app = ApplicationBuilder().token(settings.telegram_bot_token).build()
    app.bot_data["repo"] = repo

    _keyboard_buttons = filters.Regex(
        "^(📋 My Topics|❌ Remove Topic|🌐 Languages|📰 Sources|📊 Stats"
        "|⏸ Pause Topic|▶️ Resume Topic|📡 Add Channel|📡 My Channels"
        "|📬 Digest|❓ Help)$"
    )

    add_channel_conv = ConversationHandler(
        entry_points=[
            CommandHandler("add_channel", add_channel_entry),
            MessageHandler(filters.Regex("^📡 Add Channel$"), add_channel_entry),
        ],
        states={
            WAITING_FOR_CHANNEL: [
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND & ~_keyboard_buttons,
                    add_channel_receive,
                ),
            ],
        },
        fallbacks=[
            CommandHandler("cancel", add_channel_cancel),
            MessageHandler(filters.COMMAND, add_channel_cancel),
        ],
    )

    add_topic_conv = ConversationHandler(
        entry_points=[
            CommandHandler("add_topic", add_topic_entry),
            MessageHandler(filters.Regex("^➕ Add Topic$"), add_topic_entry),
        ],
        states={
            WAITING_FOR_TOPIC: [
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND & ~_keyboard_buttons,
                    add_topic_receive,
                ),
            ],
        },
        fallbacks=[
            CommandHandler("cancel", add_topic_cancel),
            MessageHandler(filters.COMMAND, add_topic_cancel),
            MessageHandler(filters.Regex("^📋 My Topics$"), list_topics),
            MessageHandler(filters.Regex("^❌ Remove Topic$"), remove_topic),
            MessageHandler(filters.Regex("^🌐 Languages$"), languages_command),
            MessageHandler(filters.Regex("^📰 Sources$"), sources_command),
            MessageHandler(filters.Regex("^⏸ Pause Topic$"), pause_topic_command),
            MessageHandler(filters.Regex(r"^▶️ Resume Topic$"), resume_topic_command),
            MessageHandler(filters.Regex("^📬 Digest$"), digest_command),
            MessageHandler(filters.Regex("^❓ Help$"), help_command),
        ],
    )

    app.add_handler(add_channel_conv)
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(add_topic_conv)
    app.add_handler(MessageHandler(filters.Regex("^📋 My Topics$"), list_topics))
    app.add_handler(MessageHandler(filters.Regex("^❌ Remove Topic$"), remove_topic))
    app.add_handler(CommandHandler("list_topics", list_topics))
    app.add_handler(CommandHandler("remove_topic", remove_topic))
    app.add_handler(CommandHandler("languages", languages_command))
    app.add_handler(MessageHandler(filters.Regex("^🌐 Languages$"), languages_command))
    app.add_handler(CommandHandler("sources", sources_command))
    app.add_handler(MessageHandler(filters.Regex("^📰 Sources$"), sources_command))
    app.add_handler(CommandHandler("stats", stats_command))
    app.add_handler(MessageHandler(filters.Regex("^📊 Stats$"), stats_command))
    app.add_handler(CommandHandler("digest", digest_command))
    app.add_handler(CallbackQueryHandler(digest_toggle_callback, pattern=r"^digest_toggle$"))
    app.add_handler(CallbackQueryHandler(digest_hour_callback, pattern=r"^digest_hour:"))
    app.add_handler(CallbackQueryHandler(digest_done_callback, pattern=r"^digest_done$"))
    app.add_handler(CommandHandler("pause_topic", pause_topic_command))
    app.add_handler(MessageHandler(filters.Regex("^⏸ Pause Topic$"), pause_topic_command))
    app.add_handler(CommandHandler("resume_topic", resume_topic_command))
    app.add_handler(MessageHandler(filters.Regex(r"^▶️ Resume Topic$"), resume_topic_command))
    app.add_handler(MessageHandler(filters.Regex("^📬 Digest$"), digest_command))
    app.add_handler(MessageHandler(filters.Regex("^❓ Help$"), help_command))
    app.add_handler(CallbackQueryHandler(feedback_callback, pattern=r"^fb:"))
    app.add_handler(CallbackQueryHandler(show_all_callback, pattern=r"^all:"))
    app.add_handler(CallbackQueryHandler(remove_topic_callback, pattern=r"^remove:"))
    app.add_handler(CallbackQueryHandler(pause_topic_callback, pattern=r"^pause:"))
    app.add_handler(CallbackQueryHandler(resume_topic_callback, pattern=r"^resume:"))
    app.add_handler(CallbackQueryHandler(topic_draft_callback, pattern=r"^topic:"))
    app.add_handler(CallbackQueryHandler(confirm_add_callback, pattern=r"^confirm_add:"))
    app.add_handler(CallbackQueryHandler(action_callback, pattern=r"^action:"))
    app.add_handler(CallbackQueryHandler(lang_toggle_callback, pattern=r"^lang_toggle:"))
    app.add_handler(CallbackQueryHandler(lang_done_callback, pattern=r"^lang_done$"))
    app.add_handler(CallbackQueryHandler(src_toggle_callback, pattern=r"^src_toggle:"))
    app.add_handler(CallbackQueryHandler(src_done_callback, pattern=r"^src_done$"))
    app.add_handler(CallbackQueryHandler(
        lambda u, c: u.callback_query.answer(), pattern=r"^src_noop$"
    ))
    app.add_handler(CommandHandler("list_channels", list_channels))
    app.add_handler(MessageHandler(filters.Regex("^📡 My Channels$"), list_channels))
    app.add_handler(CommandHandler("remove_channel", remove_channel))
    app.add_handler(CallbackQueryHandler(channel_mode_callback, pattern=r"^ch_mode:"))
    app.add_handler(CallbackQueryHandler(channel_remove_callback, pattern=r"^ch_remove:"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, free_text_handler))
    app.add_error_handler(_error_handler)

    return app
