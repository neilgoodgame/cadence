# Seeds ChatGPT's OAuth client - same reasoning and shape as 0001's "cadence-mcp" row.
from django.conf import settings
from django.db import migrations

CHATGPT_CLIENT_ID = "cadence-chatgpt"
CHATGPT_REDIRECT_URI = "https://chatgpt.com/connector_platform_oauth_redirect"


def seed_chatgpt_application(apps, schema_editor):
    Application = apps.get_model("oauth2_provider", "Application")
    Application.objects.get_or_create(
        client_id=CHATGPT_CLIENT_ID,
        defaults={
            "name": CHATGPT_CLIENT_ID,
            "client_type": "confidential",
            "authorization_grant_type": "authorization-code",
            "redirect_uris": CHATGPT_REDIRECT_URI,
            "client_secret": settings.OAUTH_CHATGPT_CLIENT_SECRET,
            "skip_authorization": False,
        },
    )


def unseed_chatgpt_application(apps, schema_editor):
    Application = apps.get_model("oauth2_provider", "Application")
    Application.objects.filter(client_id=CHATGPT_CLIENT_ID).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("authn", "0001_seed_mcp_oauth_application"),
    ]

    operations = [
        migrations.RunPython(seed_chatgpt_application, unseed_chatgpt_application),
    ]
