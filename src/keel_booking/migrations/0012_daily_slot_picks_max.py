from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("keel_booking", "0011_daily_slot_picks"),
    ]

    operations = [
        migrations.AddField(
            model_name="eventtype",
            name="daily_slot_picks_max",
            field=models.PositiveIntegerField(default=0, help_text="With a value above the picks: each day offers a random number of times between the picks and this, the same for every visitor and never the same number two days running."),
        ),
    ]
