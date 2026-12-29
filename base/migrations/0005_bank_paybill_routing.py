from django.db import migrations, models


class Migration(migrations.Migration):
    """BankDirectory becomes Bank (rows kept) and learns each bank's M-PESA paybill for payouts."""

    dependencies = [
        ("base", "0004_decimal_amount_fields"),
    ]

    operations = [
        migrations.RenameModel(old_name="BankDirectory", new_name="Bank"),
        migrations.AddField(model_name="bank", name="short_name", field=models.CharField(blank=True, default="", max_length=60)),
        migrations.AlterField(model_name="bank", name="code", field=models.CharField(help_text="CBK bank code, e.g. 01 for KCB", max_length=20, unique=True)),
        migrations.AddField(model_name="bank", name="paybill_number", field=models.CharField(blank=True, default="", max_length=12)),
        migrations.AddField(model_name="bank", name="paybill_verified", field=models.BooleanField(default=False, help_text="Paybill confirmed from the bank's official source")),
        migrations.AddField(model_name="bank", name="account_format", field=models.CharField(blank=True, default="", help_text="What goes in the M-PESA account field", max_length=120)),
        migrations.AddField(model_name="bank", name="account_min_length", field=models.PositiveSmallIntegerField(blank=True, null=True)),
        migrations.AddField(model_name="bank", name="account_max_length", field=models.PositiveSmallIntegerField(blank=True, null=True)),
        migrations.AddField(model_name="bank", name="source_url", field=models.URLField(blank=True, default="", max_length=300)),
    ]
