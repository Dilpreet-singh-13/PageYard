from django.db import migrations
from pgvector.django import VectorExtension


class Migration(migrations.Migration):
    dependencies = [
        ("notes", "0003_remove_aiartifact_generation_config_and_more"),
    ]

    operations = [
        VectorExtension(),
    ]
