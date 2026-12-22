"""HU12: deja los números de ticket listos para la restricción de unicidad de la migración 0005.

Antes, el ticket de caja era CAJA-<fecha y hora al segundo>, así que dos ventas cobradas en el mismo
segundo pueden tener el mismo número en datos ya guardados. Esta migración:
- convierte los tickets vacíos ("") en NULL, que sí pueden repetirse;
- en cada grupo de tickets repetidos conserva el de la venta más antigua (id menor) y renumera las demás.
"""

from django.db import migrations
from django.db.models import Count

LARGO_TICKET = 20


def nuevo_ticket(ticket, venta_id, usados):
    """Ticket nuevo para una venta repetida: los de caja toman el formato actual; los demás, su id al final."""
    if ticket.startswith("CAJA-"):
        candidato = f"CAJA-{venta_id:08d}"
    else:
        sufijo = f"-{venta_id}"
        candidato = ticket[: LARGO_TICKET - len(sufijo)] + sufijo
    intento = 1
    while candidato in usados:
        sufijo = f"-{venta_id}-{intento}"
        candidato = ticket[: LARGO_TICKET - len(sufijo)] + sufijo
        intento += 1
    return candidato


def renumerar_repetidos(apps, schema_editor):
    # Se usa el modelo histórico, no el de venta/models.py, porque la migración debe funcionar
    # aunque el modelo cambie en el futuro.
    Venta = apps.get_model("venta", "Venta")
    Venta.objects.filter(numero_ticket="").update(numero_ticket=None)

    con_ticket = Venta.objects.exclude(numero_ticket=None)
    usados = set(con_ticket.values_list("numero_ticket", flat=True))
    repetidos = con_ticket.values("numero_ticket").annotate(n=Count("id")).filter(n__gt=1)
    for grupo in repetidos:
        ticket = grupo["numero_ticket"]
        for venta in Venta.objects.filter(numero_ticket=ticket).order_by("id")[1:]:
            venta.numero_ticket = nuevo_ticket(ticket, venta.id, usados)
            usados.add(venta.numero_ticket)
            venta.save(update_fields=["numero_ticket"])


class Migration(migrations.Migration):

    dependencies = [
        ("venta", "0003_vendedor"),
    ]

    # Al revertir no se recuperan los números viejos: eran justamente los que estaban repetidos.
    operations = [migrations.RunPython(renumerar_repetidos, migrations.RunPython.noop)]
