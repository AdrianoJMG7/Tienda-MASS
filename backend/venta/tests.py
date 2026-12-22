from datetime import datetime
from importlib import import_module
from unittest import mock
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from categoria.models import Categoria
from inventario.models import Stock
from producto.models import Producto
from tienda.models import Tienda
from usuarios.models import Rol
from . import servicios
from .models import DetalleVenta, Venta

# El nombre del módulo empieza con un número, así que no se puede importar con "from ... import".
migracion_tickets = import_module("venta.migrations.0004_renumerar_tickets_repetidos")


class VentaTests(APITestCase):
    """Pruebas para la gestión de ventas."""

    def setUp(self):
        self.tienda = Tienda.objects.create(
            codigo="T-001",
            nombre="Tienda Central",
            distrito="Miraflores",
            direccion="Av. Principal 123",
        )
        self.vendedor = get_user_model().objects.create_user(
            email="vendedor@test.com",
            nombre="Vendedor Test",
            password="Test1234",
            rol=Rol.VENDEDOR,
            tienda=self.tienda,
        )
        self.producto = Producto.objects.create(
            nombre="Leche Entera",
            marca="Gloria",
            codigo_barras="1234567890123",
            categoria=Categoria.objects.create(nombre="Lácteos"),
            precio="5.50",
        )
        self.client.force_authenticate(user=self.vendedor)

    def test_crear_venta(self):
        datos = {
            "tienda": self.tienda.id,
            "vendedor": self.vendedor.id,
            "total": "11.00",
            "medio_pago": "efectivo",
            "numero_ticket": "T-001-12345",
        }
        respuesta = self.client.post("/api/ventas/ventas/", datos, format="json")
        self.assertEqual(respuesta.status_code, status.HTTP_201_CREATED)
        self.assertEqual(Venta.objects.count(), 1)
        self.assertEqual(Venta.objects.first().numero_ticket, "T-001-12345")

    def test_la_venta_queda_en_la_tienda_del_vendedor(self):
        otra = Tienda.objects.create(codigo="T-009", nombre="Otra", distrito="Comas", direccion="Av. 9")
        datos = {"tienda": otra.id, "total": "11.00", "medio_pago": "efectivo", "numero_ticket": "T-001-1"}
        respuesta = self.client.post("/api/ventas/ventas/", datos, format="json")
        self.assertEqual(respuesta.status_code, status.HTTP_201_CREATED)
        venta = Venta.objects.get()
        self.assertEqual((venta.tienda, venta.vendedor), (self.tienda, self.vendedor))

    def test_no_acepta_tickets_reservados_para_el_sistema(self):
        for ticket in ("CAJA-00000001", "web-ABC123"):
            datos = {"total": "11.00", "medio_pago": "efectivo", "numero_ticket": ticket}
            respuesta = self.client.post("/api/ventas/ventas/", datos, format="json")
            self.assertEqual(respuesta.status_code, status.HTTP_400_BAD_REQUEST, ticket)
            self.assertIn("numero_ticket", respuesta.json())
        self.assertFalse(Venta.objects.exists())

    def test_solo_los_vendedores_registran_ventas(self):
        cliente = get_user_model().objects.create_user(
            email="cliente@test.com", nombre="Cliente", password="Test1234", rol=Rol.CLIENTE
        )
        self.client.force_authenticate(user=cliente)
        datos = {"total": "11.00", "medio_pago": "efectivo", "numero_ticket": "T-001-2"}
        respuesta = self.client.post("/api/ventas/ventas/", datos, format="json")
        self.assertEqual(respuesta.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(Venta.objects.exists())


class TicketCajaTests(APITestCase):
    """HU12: cada venta en caja recibe un número de ticket que no se repite."""

    @classmethod
    def setUpTestData(cls):
        cls.tienda = Tienda.objects.create(codigo="T-001", nombre="Tienda Central", distrito="Miraflores", direccion="Av. 1")
        cls.vendedor = get_user_model().objects.create_user(
            email="vendedor@test.com", nombre="Vendedor Test", password="Test1234", rol=Rol.VENDEDOR, tienda=cls.tienda
        )
        cls.producto = Producto.objects.create(
            nombre="Leche Entera", marca="Gloria", codigo_barras="1234567890123",
            categoria=Categoria.objects.create(nombre="Lácteos"), precio="5.50",
        )
        Stock.objects.create(tienda=cls.tienda, producto=cls.producto, cantidad=10)

    def vender(self):
        return servicios.crear_venta(
            self.vendedor, self.tienda, [{"producto": self.producto.id, "cantidad": 1}], "tarjeta"
        )

    def test_sin_stock_suficiente_no_queda_nada_registrado(self):
        # La leche alcanza y el yogurt no: no debe quedar la venta ni descontarse la leche.
        yogurt = Producto.objects.create(
            nombre="Yogurt", marca="Gloria", codigo_barras="1234567890124", categoria=self.producto.categoria, precio="6.50"
        )
        Stock.objects.create(tienda=self.tienda, producto=yogurt, cantidad=1)
        self.client.force_authenticate(user=self.vendedor)
        datos = {"medio_pago": "tarjeta", "items": [
            {"producto": self.producto.id, "cantidad": 2}, {"producto": yogurt.id, "cantidad": 3},
        ]}

        respuesta = self.client.post("/api/ventas/ventas/crear/", datos, format="json")

        self.assertEqual(respuesta.status_code, status.HTTP_409_CONFLICT)
        self.assertFalse(Venta.objects.exists())
        self.assertEqual(Stock.objects.get(producto=self.producto).cantidad, 10)
        self.assertEqual(Stock.objects.get(producto=yogurt).cantidad, 1)

    def test_dos_ventas_en_el_mismo_segundo_tienen_tickets_distintos(self):
        # Se congela el reloj: con el formato anterior (fecha y hora) ambas ventas tendrían el mismo ticket.
        mismo_segundo = datetime(2026, 11, 4, 15, 30, 0, tzinfo=ZoneInfo("America/Lima"))
        with mock.patch.object(timezone, "now", return_value=mismo_segundo), mock.patch.object(
            timezone, "localtime", return_value=mismo_segundo
        ):
            primera = self.vender()
            segunda = self.vender()

        self.assertNotEqual(primera.numero_ticket, segunda.numero_ticket)
        for venta in (primera, segunda):
            self.assertEqual(venta.numero_ticket, f"CAJA-{venta.id:08d}")
            self.assertLessEqual(len(venta.numero_ticket), 20)

    def test_el_movimiento_de_stock_usa_el_ticket_final(self):
        venta = self.vender()
        self.assertTrue(venta.tienda.movimientos.filter(referencia=f"Venta {venta.numero_ticket}").exists())

    def test_la_base_no_acepta_tickets_repetidos(self):
        Venta.objects.create(tienda=self.tienda, vendedor=self.vendedor, total=1, medio_pago="tarjeta", numero_ticket="CAJA-1")
        with self.assertRaises(IntegrityError), transaction.atomic():
            Venta.objects.create(tienda=self.tienda, vendedor=self.vendedor, total=1, medio_pago="tarjeta", numero_ticket="CAJA-1")

    def test_varias_ventas_pueden_no_tener_ticket(self):
        for _ in range(2):
            Venta.objects.create(tienda=self.tienda, vendedor=self.vendedor, total=1, medio_pago="tarjeta")
        self.assertEqual(Venta.objects.filter(numero_ticket__isnull=True).count(), 2)

    def test_la_api_responde_400_si_el_ticket_ya_existe(self):
        self.client.force_authenticate(user=self.vendedor)
        datos = {"tienda": self.tienda.id, "vendedor": self.vendedor.id, "total": "5.00", "medio_pago": "efectivo", "numero_ticket": "T-001-1"}
        self.assertEqual(self.client.post("/api/ventas/ventas/", datos, format="json").status_code, status.HTTP_201_CREATED)
        respuesta = self.client.post("/api/ventas/ventas/", datos, format="json")
        self.assertEqual(respuesta.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("numero_ticket", respuesta.json())


class OrdenVentasTests(APITestCase):
    """HU12: el historial de ventas tiene un orden fijo aunque dos ventas compartan la fecha."""

    def test_ventas_con_la_misma_fecha_se_ordenan_por_id(self):
        tienda = Tienda.objects.create(codigo="T-001", nombre="Tienda Central", distrito="Miraflores", direccion="Av. 1")
        vendedor = get_user_model().objects.create_user(
            email="vendedor@test.com", nombre="Vendedor Test", password="Test1234", rol=Rol.VENDEDOR, tienda=tienda
        )
        fecha = timezone.now()
        ventas = [
            Venta.objects.create(tienda=tienda, vendedor=vendedor, total=1, medio_pago="tarjeta", fecha=fecha)
            for _ in range(3)
        ]
        Venta.objects.filter(id__in=[v.id for v in ventas]).update(fecha=fecha)
        self.client.force_authenticate(user=vendedor)

        ids = [v["id"] for v in self.client.get("/api/ventas/ventas/").json()["results"]]

        self.assertEqual(ids, sorted((v.id for v in ventas), reverse=True))


class NuevoTicketTests(APITestCase):
    """HU12: cómo la migración 0004 renombra un ticket repetido."""

    def test_formatos(self):
        nuevo = migracion_tickets.nuevo_ticket
        self.assertEqual(nuevo("CAJA-20261104153000", 7, set()), "CAJA-00000007")
        self.assertEqual(nuevo("T-001-001", 42, set()), "T-001-001-42")
        # Si el nombre ya existe, prueba con un contador; y nunca pasa de 20 caracteres.
        self.assertEqual(nuevo("T-001-001", 42, {"T-001-001-42"}), "T-001-001-42-1")
        self.assertEqual(len(nuevo("X" * 20, 123456, set())), 20)


class MigracionTicketsTests(TransactionTestCase):
    """HU12: la migración 0004 renumera los tickets repetidos que ya estaban guardados, antes de la restricción."""

    @staticmethod
    def objetivo(migracion_venta):
        """Todas las apps en su última migración, salvo venta, que queda en la migración indicada."""
        hojas = MigrationExecutor(connection).loader.graph.leaf_nodes()
        return [nodo for nodo in hojas if nodo[0] != "venta"] + [("venta", migracion_venta)]

    def setUp(self):
        # Se vuelve al esquema anterior a la restricción para poder guardar tickets repetidos.
        self.antes = self.objetivo("0003_vendedor")
        self.despues = self.objetivo("0005_numero_ticket_unico")
        ejecutor = MigrationExecutor(connection)
        ejecutor.migrate(self.antes)
        apps = ejecutor.loader.project_state(self.antes).apps
        Tienda = apps.get_model("tienda", "Tienda")
        Usuario = apps.get_model("usuarios", "Usuario")
        Venta = apps.get_model("venta", "Venta")
        tienda = Tienda.objects.create(codigo="T-001", nombre="Central", distrito="Lima", direccion="Av. 1")
        vendedor = Usuario.objects.create(email="v@test.com", nombre="Vendedor", rol="vendedor", tienda=tienda)
        crear = lambda ticket: Venta.objects.create(tienda=tienda, vendedor=vendedor, total=1, medio_pago="tarjeta", numero_ticket=ticket).id
        self.ids = {
            "caja_1": crear("CAJA-20261104153000"),
            "caja_2": crear("CAJA-20261104153000"),
            "demo_1": crear("T-001-001"),
            "demo_2": crear("T-001-001"),
            "unico": crear("WEB-ABC123"),
            "vacio_1": crear(""),
            "vacio_2": crear(""),
        }

    def tearDown(self):
        ejecutor = MigrationExecutor(connection)
        ejecutor.migrate(ejecutor.loader.graph.leaf_nodes())

    def test_renumera_los_repetidos_y_conserva_el_mas_antiguo(self):
        ejecutor = MigrationExecutor(connection)
        ejecutor.loader.build_graph()
        ejecutor.migrate(self.despues)
        Venta = ejecutor.loader.project_state(self.despues).apps.get_model("venta", "Venta")
        ticket = lambda clave: Venta.objects.get(id=self.ids[clave]).numero_ticket

        self.assertEqual(ticket("caja_1"), "CAJA-20261104153000")
        self.assertEqual(ticket("caja_2"), f"CAJA-{self.ids['caja_2']:08d}")
        self.assertEqual(ticket("demo_1"), "T-001-001")
        self.assertEqual(ticket("demo_2"), f"T-001-001-{self.ids['demo_2']}")
        self.assertEqual(ticket("unico"), "WEB-ABC123")
        self.assertIsNone(ticket("vacio_1"))
        self.assertIsNone(ticket("vacio_2"))
