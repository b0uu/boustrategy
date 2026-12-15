@{
    # Copy this file to digester.local.psd1 and replace the placeholders.
    # digester.local.psd1 is gitignored because the webhook URL is a secret.
    # Every scheduled wrapper (digester, prepare, review poller) reads it.
    DiscordWebhookUrl = "https://discord.com/api/webhooks/REPLACE_ME"

    # The bot's own Codex identity. Keep it separate from your personal
    # ~/.codex so the trading account and its usage never mix with yours.
    CodexExe = "codex"
    CodexHome = "C:\Users\Administrator\.codex-boustrategy"

    # Tedious, high-volume work: X digests.
    DigestModel = "gpt-5.6-luna"
    DigestReasoningEffort = "low"

    # One-off investment reviews. User config is ignored during authoring, so
    # the review wrappers pass the effort explicitly; without
    # ReviewReasoningEffort they use REASONING_EFFORT in
    # app/reason/codex_runner.py.
    ReviewModel = "gpt-5.6-sol"
    # ReviewReasoningEffort = "xhigh"

    # Broker sessions: cheap account/quote reads, careful execution. Both always
    # run at low reasoning effort, stated on the command line, so a config.toml
    # edit can't slow an order past its quote's expiry.
    CollectorModel = "gpt-5.6-luna"
    ExecutionModel = "gpt-5.6-sol"
    LiveProfile = "codex"
}
