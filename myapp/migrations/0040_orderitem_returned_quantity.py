from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("myapp", "0039_add_newsletter_subscriptions"),
    ]

    operations = [
        migrations.AddField(
            model_name="orderitem",
            name="returned_quantity",
            field=models.PositiveIntegerField(default=0),
        ),
    ]
