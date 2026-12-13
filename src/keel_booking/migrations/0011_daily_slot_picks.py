from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("keel_booking", "0010_decline_reason"),
    ]

    operations = [
        migrations.AddField(
            model_name="eventtype",
            name="daily_slot_picks",
            field=models.PositiveIntegerField(default=0, help_text="Offer only this many of each day's free start times, picked at random but the same for every visitor and spread across the day's hours; 0 offers them all."),
        ),
    ]
