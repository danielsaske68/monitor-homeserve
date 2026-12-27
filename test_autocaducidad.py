import base64
import unittest
from datetime import datetime, timedelta
from unittest.mock import Mock, patch

from main import (
    calcular_fecha_caducidad,
    extraer_direccion_servicio,
    ordenar_ruta_servicios,
    siguiente_estado_automatico,
    validar_orden_ruta,
)


class AutoCaducidadTests(unittest.TestCase):
    def test_login_no_confunde_url_original_con_sesion_sin_autenticar(self):
        from main import HomeServe, LOGIN_URL

        servicio = HomeServe()
        servicio.session.get = Mock(return_value=Mock(status_code=200))
        servicio.session.post = Mock(return_value=Mock(
            status_code=200,
            text="<html>Bienvenido</html>",
            url=LOGIN_URL,
        ))

        self.assertTrue(servicio.login())

    def test_postgres_connection_convierte_placeholders_sqlite(self):
        from main import PostgresConnection

        connection = Mock()
        db = PostgresConnection(connection)
        db.execute("SELECT sid FROM seguimiento WHERE sid=? AND estado=?", ("1", "318"))

        connection.execute.assert_called_once_with(
            "SELECT sid FROM seguimiento WHERE sid=%s AND estado=%s",
            ("1", "318"),
        )

    def test_archivos_se_guardan_en_la_base_remota_si_supabase_esta_configurado(self):
        from main import guardar_archivo, leer_archivo, listar_archivos

        connection = Mock()
        connection.__enter__ = Mock(return_value=connection)
        connection.__exit__ = Mock(return_value=False)
        cursor = Mock()
        cursor.fetchone.return_value = {"contenido": b"contenido persistente"}
        cursor.fetchall.return_value = [{"nombre": "servicios_123.txt"}]
        connection.execute.return_value = cursor

        import threading
        hilo_test = threading.get_ident()
        otro_hilo = Mock()
        otro_hilo.__enter__ = Mock(return_value=otro_hilo)
        otro_hilo.__exit__ = Mock(return_value=False)
        otro_hilo.execute.return_value = Mock(fetchone=Mock(return_value=None), fetchall=Mock(return_value=[]), rowcount=0)

        def get_db_falso():
            # el monitor corre en segundo plano: sus llamadas no deben contar en este test
            return connection if threading.get_ident() == hilo_test else otro_hilo

        with patch("main.SUPABASE_DB_URL", "postgresql://test"), \
                patch("main.get_db", side_effect=get_db_falso):
            guardar_archivo("servicios_123.txt", b"contenido persistente")
            contenido = leer_archivo("servicios_123.txt")
            nombres = listar_archivos()

        self.assertEqual(contenido, b"contenido persistente")
        self.assertEqual(nombres, ["servicios_123.txt"])
        self.assertEqual(connection.execute.call_count, 3)
        connection.commit.assert_called_once()

    def test_homeserve_reintenta_la_consulta_si_la_sesion_ha_caducado(self):
        from main import ASIGNACION_URL, HomeServe, LOGIN_URL, PASSWORD, USUARIO

        servicio = HomeServe()
        formulario_login = Mock(
            status_code=200,
            text='<form><input name="CODIGO"><input name="PASSW"></form>',
            url=ASIGNACION_URL,
        )
        respuesta_login = Mock(status_code=200, text="<html>Acceso correcto</html>")
        respuesta_asignacion = Mock(
            status_code=200,
            text="<html>16123456 Fontanero VALENCIA (46001)</html>",
            url=ASIGNACION_URL,
        )
        servicio.session.get = Mock(
            side_effect=[formulario_login, Mock(status_code=200), respuesta_asignacion]
        )
        servicio.session.post = Mock(return_value=respuesta_login)

        response = servicio._get_con_relogin(ASIGNACION_URL, timeout=15)

        self.assertIs(response, respuesta_asignacion)
        self.assertEqual(servicio.session.get.call_count, 3)
        servicio.session.post.assert_called_once_with(
            LOGIN_URL,
            data={"CODIGO": USUARIO, "PASSW": PASSWORD, "BTN": "Aceptar"},
            timeout=10,
        )

    def test_homeserve_no_reintenta_login_si_el_servidor_responde_500(self):
        import requests
        from main import ASIGNACION_URL, HomeServe

        servicio = HomeServe()
        respuesta = Mock(status_code=500)
        respuesta.raise_for_status.side_effect = requests.HTTPError(
            "500 Server Error",
            response=respuesta,
        )
        servicio.session.get = Mock(return_value=respuesta)
        servicio.login = Mock(return_value=False)

        with self.assertRaises(requests.HTTPError):
            servicio._get_con_relogin(ASIGNACION_URL, timeout=15)

        servicio.session.get.assert_called_once_with(ASIGNACION_URL, timeout=15)
        servicio.login.assert_not_called()

    def test_calcular_fecha_caducidad_ignora_fines_de_semana(self):
        self.assertEqual(
            calcular_fecha_caducidad(datetime(2026, 9, 5, 10, 0)),
            datetime(2026, 9, 8, 10, 0).date()
        )

    def test_siguiente_estado_automatico(self):
        self.assertEqual(siguiente_estado_automatico("348"), "318")
        self.assertEqual(siguiente_estado_automatico("320"), "318")
        self.assertEqual(siguiente_estado_automatico("318"), "318")

    def test_cambiar_estado_rechaza_si_la_web_no_confirma_el_cambio(self):
        from main import HomeServe

        servicio = HomeServe()
        servicio.session = Mock()
        servicio.session.get = Mock(return_value=Mock(text="<html></html>"))
        servicio.session.post = Mock(return_value=Mock(text="<html>OK</html>", status_code=200))

        def fake_obtener_datos_servicio(sid):
            return {"ESTADO": "348"}, "<html>ESTADO 348</html>"

        with patch("main.obtener_datos_servicio", side_effect=fake_obtener_datos_servicio):
            ok, msg = servicio.cambiar_estado("12345678", "318")

        self.assertFalse(ok)
        self.assertIn("no se confirmó", msg.lower())

    def test_extraer_direccion_servicio_nuevo(self):
        texto = (
            "16037705 Manitas fontanero Libre Para el 07/10/26 De 08:00 a 20:00 "
            "VALENCIA (46007) C/ CL CALLOSA D'EN SARRIA 2B atasco en fregadero de la cocina "
            "se necesita bomba de presión informo de las condiciones"
        )
        self.assertEqual(
            extraer_direccion_servicio(texto),
            "C/ CL CALLOSA D'EN SARRIA 2B"
        )

    def test_extraer_direccion_servicio_en_curso(self):
        texto = (
            "15712066 Servicio urgente 18/09/2026 10:00 11:00 AVENIDA DEL MAR 31 3ºA "
            "VALENCIA (46012) AVERIA EN CALDERA EN EL BAÑO"
        )
        self.assertEqual(
            extraer_direccion_servicio(texto),
            "AVENIDA DEL MAR 31 3ºA"
        )

    def test_extraer_direccion_y_mapa_solo_direccion_de_servicio_emperador(self):
        from main import botones_servicio, extraer_localidad_servicio, resumen_servicio_alerta
        from urllib.parse import unquote_plus, urlparse, parse_qs

        texto = (
            "16134641 Fontanero Libre Para el 16/11/26 De 08:00 a 20:00 EMPERADOR (46135) "
            "CAL calle DE LA TORRETA Rotura/cambio de mecanismo de cisterna CAMBIO CISTERNA."
        )

        direccion = extraer_direccion_servicio(texto)
        url = botones_servicio("16134641", texto)["inline_keyboard"][0][0]["url"]
        mapa_query = parse_qs(urlparse(url).query)["query"][0]

        self.assertEqual(direccion, "Calle DE LA TORRETA")
        self.assertEqual(extraer_localidad_servicio(texto), "EMPERADOR (46135)")
        self.assertEqual(unquote_plus(mapa_query), "Calle DE LA TORRETA, EMPERADOR (46135)")
        self.assertIn("EMPERADOR (46135)", resumen_servicio_alerta(texto, "16134641"))
        self.assertNotIn("Rotura", mapa_query)
        self.assertNotIn("16/11/26", mapa_query)

    def test_direccion_sin_prefijo_de_calle_conserva_localidad_en_mapa(self):
        from main import botones_servicio, extraer_direccion_servicio
        from urllib.parse import urlparse, parse_qs

        texto = (
            "16140088 Fontanero Urgente Libre Para el 15/11/26 De 02:41 a 05:41 "
            "PATERNA (46980) CAÑADA PUIGCAMPANA Texto manual ASEGURADA INDICA QUE LE CAE AGUA"
        )
        direccion = extraer_direccion_servicio(texto)
        url = botones_servicio("16140088", texto)["inline_keyboard"][0][0]["url"]
        mapa_query = parse_qs(urlparse(url).query)["query"][0]

        self.assertEqual(direccion, "CAÑADA PUIGCAMPANA")
        self.assertEqual(mapa_query, "CAÑADA PUIGCAMPANA, PATERNA (46980)")

    def test_resumen_servicio_alerta_incluye_comentario_y_mapa_solo_direccion(self):
        from main import botones_servicio, resumen_servicio_alerta

        texto = (
            "16037705 Manitas fontanero Libre Para el 07/10/26 De 08:00 a 20:00 "
            "VALENCIA (46007) C/ CL CALLOSA D'EN SARRIA 2B atasco en fregadero de la cocina "
            "se necesita bomba de presión informo de las condiciones"
        )

        resumen = resumen_servicio_alerta(texto)
        self.assertIn("atasco en fregadero de la cocina", resumen.lower())
        self.assertIn("C/ CL CALLOSA D'EN SARRIA 2B", resumen)
        self.assertIn("16037705", resumen_servicio_alerta(texto, "16037705"))
        self.assertIn("google.com/maps/search", botones_servicio("1", texto)["inline_keyboard"][0][0]["url"])
        self.assertIn("VALENCIA", botones_servicio("1", texto)["inline_keyboard"][0][0]["url"].upper())
        self.assertIn("46007", botones_servicio("1", texto)["inline_keyboard"][0][0]["url"])
        self.assertNotIn("20:00", botones_servicio("1", texto)["inline_keyboard"][0][0]["url"].upper())
        self.assertTrue(any(
            button.get("callback_data") == "SPAM_1"
            for row in botones_servicio("1", texto)["inline_keyboard"]
            for button in row
        ))
        self.assertTrue(any(
            button.get("callback_data") == "ACEPTAR_1"
            for row in botones_servicio("1", texto)["inline_keyboard"]
            for button in row
        ))
        keyboard = botones_servicio("1", texto)["inline_keyboard"]
        self.assertEqual(
            [button.get("callback_data") for button in keyboard[1]],
            ["ACEPTAR_1", "RECHAZAR_1"],
        )
        self.assertEqual(
            [button.get("callback_data") for button in keyboard[2]],
            ["FORZAR_1", "SPAM_1"],
        )
        self.assertEqual([row[0]["callback_data"] for row in keyboard[3:]], ["WEB"])
        self.assertEqual(keyboard[2][1]["text"], "🚫 Spam")

    def test_menu_inicio_conserva_su_distribucion_anterior(self):
        from main import botones

        keyboard = botones()["inline_keyboard"]

        self.assertEqual(len(keyboard), 5)
        self.assertEqual(keyboard[2][0]["callback_data"], "CAMBIAR")
        self.assertEqual(keyboard[3][0]["callback_data"], "CURSO")
        self.assertEqual(keyboard[3][1]["callback_data"], "NUM_SERV")

    def test_volver_a_web_muestra_todos_los_servicios(self):
        from main import mostrar_lista_servicios_nuevos

        servicios = {
            "16140088": "16140088 Fontanero PATERNA (46980) CAÑADA PUIGCAMPANA",
            "16134641": "16134641 Fontanero EMPERADOR (46135) CAL calle DE LA TORRETA",
        }
        with patch("main.tg_edit") as tg_edit, patch("main.tg_send") as tg_send:
            mostrar_lista_servicios_nuevos("chat", 10, servicios)

        tg_edit.assert_called_once()
        self.assertIn("16140088", tg_edit.call_args.args[2])
        self.assertIn("16134641", tg_send.call_args.args[1])

    def test_spam_servicio_caduca_y_se_limpia_al_cambiar_el_dia(self):
        from main import bloquear_servicio_spam, limpiar_spam_caducado, servicio_en_spam

        sid = "spam_expiracion_test"
        hoy = datetime.now().date()
        manana = (hoy + timedelta(days=1)).isoformat()
        bloquear_servicio_spam(sid, hoy.isoformat())

        self.assertTrue(servicio_en_spam(sid, hoy.isoformat()))
        self.assertFalse(servicio_en_spam("otro_servicio_test", hoy.isoformat()))
        self.assertFalse(servicio_en_spam(sid, manana))
        self.assertEqual(limpiar_spam_caducado(manana), 1)
        self.assertFalse(servicio_en_spam(sid, manana))

    def test_forzar_aceptar_vale_solo_para_hoy_y_se_limpia_al_cambiar_el_dia(self):
        from main import (
            cancelar_autoaceptar,
            limpiar_autoaceptar_caducado,
            programar_autoaceptar,
            servicio_autoaceptar,
        )

        sid = "forzar_aceptar_persistencia_test"
        hoy = datetime.now().date()
        manana = (hoy + timedelta(days=1)).isoformat()
        programar_autoaceptar(sid, hoy.isoformat())

        self.assertTrue(servicio_autoaceptar(sid, hoy.isoformat()))
        self.assertFalse(servicio_autoaceptar("otro_servicio_test", hoy.isoformat()))
        self.assertFalse(servicio_autoaceptar(sid, manana))
        self.assertEqual(limpiar_autoaceptar_caducado(manana), 1)
        self.assertFalse(cancelar_autoaceptar(sid))

    def test_forzar_aceptar_no_se_borra_cuando_el_servicio_desaparece_el_mismo_dia(self):
        from main import cancelar_autoaceptar, limpiar_autoaceptar_caducado, programar_autoaceptar, servicio_autoaceptar

        sid = "forzar_ausente_mismo_dia_test"
        programar_autoaceptar(sid)
        limpiar_autoaceptar_caducado()  # solo borra días anteriores
        self.assertTrue(servicio_autoaceptar(sid))
        cancelar_autoaceptar(sid)

    def test_boton_forzar_aceptar_se_mantiene_activo_aunque_acepte_o_falle(self):
        from main import PENDIENTES_AUTOACEPTAR, app, cancelar_autoaceptar, intentar_autoaceptar, servicio_autoaceptar

        sid = "forzar_aceptar_callback_test"
        client = app.test_client()

        def enviar_forzar():
            return client.post(
                "/telegram_webhook",
                json={
                    "callback_query": {
                        "id": "callback-test",
                        "data": f"FORZAR_{sid}",
                        "message": {
                            "message_id": 1,
                            "chat": {"id": "chat-forzar-test"},
                        },
                    }
                },
            )

        cancelar_autoaceptar(sid)
        with patch("main.tg_answer"), patch("main.guardar_usuario"), patch("main.tg_edit"), \
                patch("main.aceptar_servicio", return_value=False):
            response = enviar_forzar()
        self.assertEqual(response.status_code, 200)
        self.assertTrue(servicio_autoaceptar(sid))
        self.assertIn(sid, PENDIENTES_AUTOACEPTAR)

        with patch("main.aceptar_servicio", return_value=False) as aceptar:
            self.assertFalse(intentar_autoaceptar(sid))
        aceptar.assert_called_once_with(sid)
        self.assertTrue(servicio_autoaceptar(sid))

        with patch("main.aceptar_servicio", return_value=True) as aceptar:
            self.assertTrue(intentar_autoaceptar(sid))
        aceptar.assert_called_once_with(sid)
        self.assertTrue(servicio_autoaceptar(sid))  # sigue forzado hoy
        self.assertNotIn(sid, PENDIENTES_AUTOACEPTAR)
        cancelar_autoaceptar(sid)

    def test_forzado_que_vuelve_a_salir_hoy_se_acepta_solo_y_manda_confirmacion_ok(self):
        from main import procesar_servicio_monitor

        sid = "forzar_vuelve_a_salir_test"
        with patch.dict("main.SERVICIOS_ACTUALES", {}, clear=True), \
                patch("main.servicio_en_spam", return_value=False), \
                patch("main.servicio_autoaceptar", return_value=True), \
                patch("main.aceptar_servicio", return_value=True) as aceptar, \
                patch("main.obtener_usuarios", return_value=["1"]), \
                patch("main.tg_send") as tg_send:
            procesar_servicio_monitor(sid, "servicio nuevo")

        aceptar.assert_called_once_with(sid)
        self.assertEqual(tg_send.call_count, 1)
        mensaje = tg_send.call_args.args[1]
        self.assertIn("aceptado automáticamente", mensaje)
        self.assertIn(sid, mensaje)
        self.assertNotIn("Nuevo servicio", mensaje)
        self.assertEqual(len(tg_send.call_args.args), 2)  # sin botones

    def test_forzado_ya_aceptado_que_sigue_visible_no_se_vuelve_a_aceptar(self):
        from main import procesar_servicio_monitor

        sid = "forzar_sigue_visible_test"
        with patch.dict("main.SERVICIOS_ACTUALES", {sid: "visible"}, clear=True), \
                patch("main.servicio_en_spam", return_value=False), \
                patch("main.servicio_autoaceptar", return_value=True), \
                patch("main.aceptar_servicio", return_value=True) as aceptar, \
                patch("main.tg_send") as tg_send:
            procesar_servicio_monitor(sid, "visible")

        aceptar.assert_not_called()
        tg_send.assert_not_called()

    def test_forzado_pendiente_se_reintenta_en_silencio_mientras_sigue_visible(self):
        from main import procesar_servicio_monitor

        sid = "forzar_pendiente_visible_test"
        with patch.dict("main.SERVICIOS_ACTUALES", {sid: "visible"}, clear=True), \
                patch("main.PENDIENTES_AUTOACEPTAR", {sid}), \
                patch("main.servicio_en_spam", return_value=False), \
                patch("main.servicio_autoaceptar", return_value=True), \
                patch("main.intentar_autoaceptar", return_value=False) as intentar, \
                patch("main.tg_send") as tg_send:
            procesar_servicio_monitor(sid, "visible")

        intentar.assert_called_once_with(sid)
        tg_send.assert_not_called()

    def test_forzado_pendiente_que_por_fin_se_acepta_manda_confirmacion_ok(self):
        from main import procesar_servicio_monitor

        sid = "forzar_pendiente_acepta_test"
        with patch.dict("main.SERVICIOS_ACTUALES", {sid: "visible"}, clear=True), \
                patch("main.PENDIENTES_AUTOACEPTAR", {sid}), \
                patch("main.servicio_en_spam", return_value=False), \
                patch("main.servicio_autoaceptar", return_value=True), \
                patch("main.intentar_autoaceptar", return_value=True), \
                patch("main.obtener_usuarios", return_value=["1"]), \
                patch("main.tg_send") as tg_send:
            procesar_servicio_monitor(sid, "visible")

        self.assertEqual(tg_send.call_count, 1)
        self.assertIn("aceptado automáticamente", tg_send.call_args.args[1])

    def test_forzado_nuevo_que_no_se_puede_aceptar_avisa_del_fallo(self):
        from main import procesar_servicio_monitor

        sid = "forzar_nuevo_falla_test"
        with patch.dict("main.SERVICIOS_ACTUALES", {}, clear=True), \
                patch("main.servicio_en_spam", return_value=False), \
                patch("main.servicio_autoaceptar", return_value=True), \
                patch("main.intentar_autoaceptar", return_value=False), \
                patch("main.obtener_usuarios", return_value=["1"]), \
                patch("main.tg_send") as tg_send:
            procesar_servicio_monitor(sid, "servicio nuevo")

        self.assertEqual(tg_send.call_count, 1)
        self.assertIn("No se pudo aceptar", tg_send.call_args.args[1])

    def test_pausa_nocturna_de_00_a_04_hora_de_espana(self):
        from main import ZONA_ESPANA, segundos_hasta_fin_pausa

        def hora(h, m=0):
            base = datetime(2026, 12, 16, h, m, 0)
            return base.replace(tzinfo=ZONA_ESPANA) if ZONA_ESPANA else base

        self.assertEqual(segundos_hasta_fin_pausa(hora(23, 59)), 0)
        self.assertEqual(segundos_hasta_fin_pausa(hora(0, 0)), 4 * 3600)
        self.assertEqual(segundos_hasta_fin_pausa(hora(3, 30)), 1800)
        self.assertEqual(segundos_hasta_fin_pausa(hora(4, 0)), 0)
        self.assertEqual(segundos_hasta_fin_pausa(hora(12, 0)), 0)

    def test_intervalo_por_defecto_es_20_segundos(self):
        import os
        import main

        if os.getenv("INTERVALO_SEGUNDOS") is None:
            self.assertEqual(main.INTERVALO, 20)

    def test_enlace_mapa_no_usa_el_mensaje_completo_si_no_reconoce_direccion(self):
        from main import botones_servicio

        texto = "16000001 Manitas fontanero Libre Para el 07/10/26 De 08:00 a 20:00 VALENCIA (46007)"
        mapa = botones_servicio("16000001", texto)["inline_keyboard"][0][0]["url"]

        self.assertEqual(mapa, "https://www.google.com/maps")
        self.assertNotIn("16000001", mapa)

    def test_extraer_direccion_servicio_acepta_prefijos_valencianos(self):
        from main import parsear_servicios_texto

        texto = (
            "16045789|Carrer de la Verge 14 2 2 46001-Valencia\n"
            "16045790|C/CL. MESTRE ALBERT 5 46006-Valencia\n"
            "16045791|Avinguda del Mar 22 46012-Valencia\n"
            "16045792|Carretera de Sagunto 12 46001-Valencia"
        )
        servicios = parsear_servicios_texto(texto)
        self.assertEqual(servicios["16045789"], "Carrer de la Verge 14 2 2 46001-Valencia")
        self.assertEqual(servicios["16045790"], "C/CL. MESTRE ALBERT 5 46006-Valencia")
        self.assertEqual(servicios["16045791"], "Avinguda del Mar 22 46012-Valencia")
        self.assertEqual(servicios["16045792"], "Carretera de Sagunto 12 46001-Valencia")

    def test_parsear_servicios_texto_ignora_id_duplicado_y_prefijo_manitas(self):
        from main import importar_ruta_desde_texto, obtener_ruta_diaria, parsear_servicios_texto

        texto = (
            "16035845|16035845 Manitas fontanero C/CL. ESPIGOL Carrer Espigol, 19 19 2 8 46980-PATERNA "
            "En espera de Cliente por indicaciones 05/10/2026 13/10/2026 08/10/2026 de 08:00 a 20:00 RGA Manitas"
        )

        servicios = parsear_servicios_texto(texto)
        self.assertEqual(servicios["16035845"], "C/CL. ESPIGOL Carrer Espigol, 19 19 2 8 46980-PATERNA")

        chat_id = "ruta_import_id_duplicado"
        count = importar_ruta_desde_texto(chat_id, texto)
        rows = obtener_ruta_diaria(chat_id)

        self.assertEqual(count, 1)
        self.assertTrue(rows[0]["direccion"].startswith("C/CL. ESPIGOL"))
        self.assertNotIn("Manitas fontanero", rows[0]["direccion"])

    def test_ordenar_ruta_servicios_prioriza_horario_y_zona(self):
        items = [
            ("A", "Paterna - Carrer Espigol 19"),
            ("B", "La Pobla de Farnals - Carrer Vicent Galmes 34"),
            ("C", "Meliana - Carrer Glories Valencianes 8"),
            ("D", "Rafelbunyol - Carrer Filomena Bernet 2"),
        ]
        ordered = ordenar_ruta_servicios(items)
        self.assertEqual([sid for sid, _ in ordered], ["A", "C", "D", "B"])

    def test_validar_orden_ruta(self):
        rows = [
            {"orden": 0, "direccion": "Calle A 1"},
            {"orden": 1, "direccion": "Calle B 2"},
            {"orden": 2, "direccion": "Calle C 3"},
        ]
        validado = validar_orden_ruta(rows)
        self.assertTrue(validado["ok"])
        self.assertEqual(validado["hora_esperada"], ["09:00", "10:00", "11:00"])

    def test_ordenar_por_duracion_visita_primero_lo_mas_cercano(self):
        from main import ordenar_por_duracion

        # salida y cuatro puntos (en desorden): el mejor circuito es salida -> a -> b -> c -> d
        puntos = [(0, 0), (6, 8), (4, 0), (0, 5), (8, 3)]  # índices 1..4 = c, a, d, b
        duraciones = [[((p[0] - q[0]) ** 2 + (p[1] - q[1]) ** 2) ** 0.5 for q in puntos] for p in puntos]

        self.assertEqual(ordenar_por_duracion(duraciones, 4), [1, 3, 0, 2])  # a, b, c, d
        self.assertEqual(ordenar_por_duracion([[0, 5], [5, 0]], 1), [0])
        self.assertEqual(ordenar_por_duracion([[0]], 0), [])

    def test_enlaces_google_maps_trocea_en_tramos_de_10_paradas(self):
        from main import enlaces_google_maps

        paradas = [f"Calle {i}, Valencia" for i in range(1, 24)]
        enlaces = enlaces_google_maps("Salida 1", paradas)

        self.assertEqual(len(enlaces), 3)
        self.assertIn("origin=Salida+1", enlaces[0])
        self.assertIn("destination=Calle+10%2C+Valencia", enlaces[0])
        self.assertIn("origin=Calle+10%2C+Valencia", enlaces[1])  # cada tramo sale donde acabó el anterior
        self.assertIn("destination=Calle+23%2C+Valencia", enlaces[2])
        self.assertEqual(len(enlaces_google_maps("Salida", ["Calle A"])), 1)
        self.assertNotIn("waypoints", enlaces_google_maps("Salida", ["Calle A"])[0])

    def _ordenar_con_mapa_falso(self, chat_id, coordenadas, **parches):
        """Ejecuta ordenar_ruta_optima sin red: geolocalización y carreteras simuladas con coordenadas dadas."""
        import route_core
        from main import ordenar_ruta_optima

        def geo(reg, pause=True):
            xy = coordenadas.get(reg["expediente"])
            return ({"lat": xy[0], "lon": xy[1], "resultado": "x", "consulta_usada": "q", "proveedor": "t"}, None) if xy else (None, "sin coincidencia")

        def matriz(coords):
            d = [[abs(a[0] - b[0]) * 1000 + abs(a[1] - b[1]) * 1000 for b in coords] for a in coords]
            return d, d

        with patch.dict("main.GEOCACHE", {}, clear=True), \
                patch.object(route_core, "geocodificar_orden", geo), \
                patch.object(route_core, "matriz_carretara", matriz), \
                patch.object(route_core, "LAT_SALIDA", 0.0), patch.object(route_core, "LON_SALIDA", 0.0):
            return ordenar_ruta_optima(chat_id, **parches)

    def test_ordenar_ruta_desde_la_web_guarda_el_orden_y_manda_no_localizados_al_final(self):
        from main import obtener_ruta_diaria

        chat_id = "ordenar_web_test"
        servicios = {
            "16000001": "C/Lejos 1 46001-VALENCIA",
            "16000002": "C/Cerca 2 46001-VALENCIA",
            "16000003": "C/Perdida 3 46001-VALENCIA",
            "16000004": "C/Media 4 46001-VALENCIA",
        }
        coordenadas = {"16000001": (2.0, 2.0), "16000002": (1.0, 0.0), "16000004": (0.0, 3.0)}
        with patch("main.homeserve") as hs, patch("main.parsear_servicios_texto", return_value=servicios):
            hs._get_con_relogin.return_value = Mock(text="")
            res = self._ordenar_con_mapa_falso(chat_id, coordenadas)

        self.assertEqual(res["fuente"], "web")
        self.assertEqual([r["sid"] for r in res["ruta"]], ["16000002", "16000001", "16000004", "16000003"])
        self.assertEqual([r["sid"] for r in res["no_localizados"]], ["16000003"])
        self.assertAlmostEqual(res["km"], 7.0, places=3)
        guardadas = obtener_ruta_diaria(chat_id)
        self.assertEqual([(f["sid"], f["orden"]) for f in guardadas],
                         [("16000002", 0), ("16000001", 1), ("16000004", 2), ("16000003", 3)])
        self.assertEqual(len(res["enlaces"]), 1)

    def test_ordenar_ruta_con_servicios_pendientes_reordena_esos_y_respeta_completados(self):
        from main import completar_ruta_diaria, guardar_ruta_diaria, obtener_ruta_diaria

        chat_id = "ordenar_ruta_existente_test"
        fecha = datetime.now().date().isoformat()
        guardar_ruta_diaria(chat_id, "16000011", "C/Lejos 1 46001-VALENCIA", fecha=fecha, orden=0)
        guardar_ruta_diaria(chat_id, "16000012", "C/Cerca 2 46001-VALENCIA", fecha=fecha, orden=1)
        guardar_ruta_diaria(chat_id, "16000013", "C/Hecha 3 46001-VALENCIA", fecha=fecha, orden=2)
        completar_ruta_diaria(chat_id, "16000013", fecha=fecha)
        coordenadas = {"16000011": (5.0, 0.0), "16000012": (1.0, 0.0), "16000013": (2.0, 0.0)}

        with patch("main.homeserve") as hs:
            res = self._ordenar_con_mapa_falso(chat_id, coordenadas, fecha=fecha)
            hs._get_con_relogin.assert_not_called()  # había ruta: no se vuelve a la web

        self.assertEqual(res["fuente"], "ruta")
        self.assertEqual([r["sid"] for r in res["ruta"]], ["16000012", "16000011"])
        filas = {f["sid"]: f for f in obtener_ruta_diaria(chat_id, fecha)}
        self.assertEqual((filas["16000012"]["orden"], filas["16000011"]["orden"]), (0, 1))
        self.assertTrue(filas["16000013"]["completado"])  # lo completado sigue completado

    def test_ordenar_ruta_no_vuelve_a_meter_desde_la_web_lo_ya_completado(self):
        from main import completar_ruta_diaria, guardar_ruta_diaria, obtener_ruta_diaria

        chat_id = "ordenar_web_completados_test"
        fecha = datetime.now().date().isoformat()
        guardar_ruta_diaria(chat_id, "16000021", "C/Hecha 1 46001-VALENCIA", fecha=fecha, orden=0)
        completar_ruta_diaria(chat_id, "16000021", fecha=fecha)
        servicios = {"16000021": "C/Hecha 1 46001-VALENCIA", "16000022": "C/Nueva 2 46001-VALENCIA"}
        coordenadas = {"16000021": (1.0, 0.0), "16000022": (2.0, 0.0)}

        with patch("main.homeserve") as hs, patch("main.parsear_servicios_texto", return_value=servicios):
            hs._get_con_relogin.return_value = Mock(text="")
            res = self._ordenar_con_mapa_falso(chat_id, coordenadas, fecha=fecha)

        self.assertEqual([r["sid"] for r in res["ruta"]], ["16000022"])
        activos = [f["sid"] for f in obtener_ruta_diaria(chat_id, fecha) if not f["completado"]]
        self.assertEqual(activos, ["16000022"])

    def test_ordenar_ruta_sin_servicios_devuelve_none_y_sin_localizar_ninguno_falla_sin_tocar_nada(self):
        from main import guardar_ruta_diaria, obtener_ruta_diaria

        with patch("main.homeserve") as hs, patch("main.parsear_servicios_texto", return_value={}):
            hs._get_con_relogin.return_value = Mock(text="")
            self.assertIsNone(self._ordenar_con_mapa_falso("ordenar_vacio_test", {}))

        chat_id = "ordenar_sin_coordenadas_test"
        fecha = datetime.now().date().isoformat()
        guardar_ruta_diaria(chat_id, "16000031", "C/Perdida 1 46001-VALENCIA", fecha=fecha, orden=7)
        with self.assertRaises(RuntimeError):
            self._ordenar_con_mapa_falso(chat_id, {}, fecha=fecha)
        self.assertEqual(obtener_ruta_diaria(chat_id, fecha)[0]["orden"], 7)

    def test_botones_ordenar_ruta_aparecen_en_el_menu_de_ruta_y_lanzan_el_proceso(self):
        from main import ORDENANDO_RUTA, app

        client = app.test_client()
        chat = "chat-ordenar-test"

        def pulsar(data):
            return client.post(
                "/telegram_webhook",
                json={"callback_query": {"id": "cb", "data": data, "message": {"message_id": 5, "chat": {"id": chat}}}},
            )

        with patch("main.tg_answer"), patch("main.guardar_usuario"), patch("main.tg_edit") as tg_edit:
            self.assertEqual(pulsar("RUTA_DEL_DIA").status_code, 200)
        self.assertIn("ORDENAR_RUTA", str(tg_edit.call_args.args[3]))

        ORDENANDO_RUTA.discard(chat)
        with patch("main.tg_answer"), patch("main.guardar_usuario"), patch("main.tg_edit") as tg_edit, \
                patch("main.threading.Thread") as hilo:
            self.assertEqual(pulsar("ORDENAR_RUTA").status_code, 200)
            self.assertEqual(pulsar("ORDENAR_RUTA").status_code, 200)  # segunda pulsación: ya está en marcha
        self.assertEqual(hilo.call_count, 1)
        hilo.return_value.start.assert_called_once()
        self.assertEqual(tg_edit.call_count, 1)
        self.assertIn("Ordenando", tg_edit.call_args.args[2])
        ORDENANDO_RUTA.discard(chat)

    def test_ordenar_ruta_y_avisar_manda_resumen_con_mapa_y_libera_el_candado(self):
        from main import ORDENANDO_RUTA, ordenar_ruta_y_avisar

        chat = "chat-avisar-test"
        ORDENANDO_RUTA.add(chat)
        res = {
            "fuente": "web", "km": 12.34, "minutos": 45.6, "origen": "Salida <1>",
            "ruta": [{"sid": "16000041", "texto": "C/Uno 1 & 2 46001-VALENCIA"}, {"sid": "16000042", "texto": "C/Dos 2 46001-VALENCIA"}],
            "no_localizados": [{"sid": "16000042", "texto": "C/Dos 2 46001-VALENCIA"}],
            "enlaces": ["https://www.google.com/maps/dir/?api=1&origin=a&destination=b"],
        }
        with patch("main.ordenar_ruta_optima", return_value=res), patch("main.tg_edit") as tg_edit:
            ordenar_ruta_y_avisar(chat, 9, "2026-12-16")

        texto, teclado = tg_edit.call_args.args[2], tg_edit.call_args.args[3]
        self.assertIn("12.3 km", texto)
        self.assertIn("45 min", texto)
        self.assertIn("&amp;", texto)  # el HTML de las direcciones va escapado
        self.assertIn("No pude localizar", texto)
        self.assertEqual(teclado["inline_keyboard"][0][0]["url"], res["enlaces"][0])
        self.assertNotIn(chat, ORDENANDO_RUTA)

        ORDENANDO_RUTA.add(chat)
        with patch("main.ordenar_ruta_optima", side_effect=RuntimeError("sin red")), patch("main.tg_edit") as tg_edit:
            ordenar_ruta_y_avisar(chat, 9, "2026-12-16")
        self.assertIn("No se pudo ordenar la ruta: sin red", tg_edit.call_args.args[2])
        self.assertNotIn(chat, ORDENANDO_RUTA)

    def test_panel_nube_muestra_botones_exportar_importar(self):
        from main import app

        client = app.test_client()
        auth = base64.b64encode(b"admin:1234").decode("utf-8")
        response = client.get("/", headers={"Authorization": f"Basic {auth}"})

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Exportar", response.data)
        self.assertIn(b"Importar", response.data)

    def test_health_endpoint_publico_devuelve_ok(self):
        from main import app

        response = app.test_client().get("/health")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"ok": True})

    def test_limpiar_ruta_dia_borra_servicios_guardados(self):
        from main import guardar_ruta_diaria, limpiar_ruta_dia, obtener_ruta_diaria

        chat_id = "ruta_limpiar_test"
        fecha = datetime.now().date().isoformat()
        guardar_ruta_diaria(chat_id, "160001", "Calle A 1", fecha=fecha, orden=0)
        guardar_ruta_diaria(chat_id, "160002", "Calle B 2", fecha=fecha, orden=1)

        deleted = limpiar_ruta_dia(chat_id, fecha)
        rows = obtener_ruta_diaria(chat_id, fecha)

        self.assertEqual(deleted, 2)
        self.assertEqual(rows, [])

    def test_importar_ruta_asigna_horarios_con_margen_de_1_hora(self):
        from main import importar_ruta_desde_texto, obtener_ruta_diaria

        chat_id = "ruta_import_test"
        texto = "Calle A 1\nCalle B 2\nCalle C 3"

        count = importar_ruta_desde_texto(chat_id, texto)
        rows = obtener_ruta_diaria(chat_id)

        self.assertEqual(count, 3)
        self.assertEqual([row["orden"] for row in rows], [0, 1, 2])
        self.assertEqual([f"{9 + row['orden']:02d}:00" for row in rows], ["09:00", "10:00", "11:00"])

    def test_importar_ruta_limpia_direccion_y_descarta_estado(self):
        from main import importar_ruta_desde_texto, obtener_ruta_diaria

        chat_id = "ruta_import_limpieza"
        texto = (
            "16038937|C/Barco 1635 46024-VALENCIA "
            "En espera de Profesional por confirmacion del Siniestro 08/10/2026 08/10/2026 de 08:00 a 20:00"
        )

        count = importar_ruta_desde_texto(chat_id, texto)
        rows = obtener_ruta_diaria(chat_id)

        self.assertEqual(count, 1)
        self.assertTrue(rows[0]["direccion"].startswith("C/Barco 1635 46024-VALENCIA"))
        self.assertNotIn("En espera de Profesional", rows[0]["direccion"])
        self.assertNotIn("08:00 a 20:00", rows[0]["direccion"])

    def test_importar_ruta_acepta_formato_id_guion_direccion(self):
        from main import importar_ruta_desde_texto, obtener_ruta_diaria

        chat_id = "ruta_import_guion"
        texto = "16016046 - Carrer INGENIERO JOAQUIN BENLLOCH 27, valencia"

        count = importar_ruta_desde_texto(chat_id, texto)
        rows = obtener_ruta_diaria(chat_id)

        self.assertEqual(count, 1)
        self.assertEqual(rows[0]["sid"], "16016046")
        self.assertTrue(rows[0]["direccion"].startswith("Carrer INGENIERO JOAQUIN BENLLOCH 27"))
        self.assertNotIn("16016046", rows[0]["direccion"])

    def test_etiqueta_ruta_muestra_hoy_o_dia_siguiente(self):
        from main import etiqueta_fecha_ruta

        self.assertEqual(etiqueta_fecha_ruta(datetime.now().date()), "Hoy")
        self.assertNotIn("Para", etiqueta_fecha_ruta(datetime.now().date() + timedelta(days=1)))

    def test_construir_mensaje_cita_usa_misma_etiqueta_de_fecha(self):
        from main import construir_mensaje_cita

        texto_hoy = construir_mensaje_cita("Calle Falsa 123", "09:00", "Hoy")
        self.assertIn("para mañana", texto_hoy.lower())
        self.assertNotIn("para hoy", texto_hoy.lower())
        self.assertNotIn("para el", texto_hoy.lower())

        texto_manana = construir_mensaje_cita("Calle Falsa 123", "09:00")
        self.assertIn("para mañana", texto_manana.lower())
        self.assertNotIn("para 10/", texto_manana.lower())

        texto_fecha = construir_mensaje_cita("Calle Falsa 123", "09:00", "17/oct")
        self.assertIn("para el 17/oct", texto_fecha.lower())
        self.assertNotIn("para 17/oct", texto_fecha.lower())

    def test_generar_mensaje_cita_sid_usa_telefono_preferido_si_se_pasa(self):
        from main import generar_mensaje_cita_sid

        with patch("main.obtener_datos_servicio") as mock_obtener:
            mock_obtener.return_value = ({
                "TELEFONOS": "612345678 963456789",
                "DOMICILIO": "Calle Falsa 123",
                "POBLACION-PROVINCIA": "Valencia",
            }, "")

            telefono, _ = generar_mensaje_cita_sid("12345678", "01/01/2026 09:00", telefono_preferido="963456789")
            self.assertEqual(telefono, "963456789")

            telefono_default, _ = generar_mensaje_cita_sid("12345678", "01/01/2026 09:00")
            self.assertEqual(telefono_default, "612345678")

    def test_boton_cambiar_numero_usa_texto_verde_y_pasa_al_siguiente_telefono(self):
        from main import boton_cambiar_numero

        boton = boton_cambiar_numero("12345678", 0, 2)

        self.assertEqual(boton["text"], "🟢 Cambiar número")
        self.assertEqual(boton["callback_data"], "RUTA_TEL_12345678_1")

    def test_mover_ruta_fecha_no_borra_si_es_la_misma_fecha(self):
        from main import guardar_ruta_diaria, obtener_ruta_diaria, mover_ruta_fecha

        chat_id = "ruta_misma_fecha"
        fecha = datetime.now().date().isoformat()
        guardar_ruta_diaria(chat_id, "160001", "Calle A 1", fecha=fecha, orden=0)
        guardar_ruta_diaria(chat_id, "160002", "Calle B 2", fecha=fecha, orden=1)

        moved = mover_ruta_fecha(chat_id, fecha, fecha)
        rows = obtener_ruta_diaria(chat_id, fecha)

        self.assertEqual(moved, 0)
        self.assertEqual(len(rows), 2)

    def test_mover_ruta_fecha_conserva_la_ruta_original(self):
        from main import guardar_ruta_diaria, obtener_ruta_diaria, mover_ruta_fecha

        chat_id = "ruta_conserva_original"
        origen = datetime.now().date().isoformat()
        destino = (datetime.now().date() + timedelta(days=1)).isoformat()
        guardar_ruta_diaria(chat_id, "160001", "Calle A 1", fecha=origen, orden=0)
        guardar_ruta_diaria(chat_id, "160002", "Calle B 2", fecha=origen, orden=1)

        moved = mover_ruta_fecha(chat_id, origen, destino)
        rows_origen = obtener_ruta_diaria(chat_id, origen)
        rows_destino = obtener_ruta_diaria(chat_id, destino)

        self.assertEqual(moved, 2)
        self.assertEqual(len(rows_origen), 2)
        self.assertEqual(len(rows_destino), 2)

    def test_ajustar_fecha_misma_fecha_actualiza_estado_sin_error(self):
        from main import RUTA_FECHA_STATE, actualizar_fecha_ruta_estado, guardar_ruta_diaria

        chat_id = "ruta_ajuste_misma_fecha"
        fecha = datetime.now().date().isoformat()
        RUTA_FECHA_STATE[chat_id] = fecha
        guardar_ruta_diaria(chat_id, "160001", "Calle A 1", fecha=fecha, orden=0)

        resultado = actualizar_fecha_ruta_estado(chat_id, fecha)

        self.assertTrue(resultado["updated"])
        self.assertTrue(resultado["same_date"])
        self.assertEqual(RUTA_FECHA_STATE[chat_id], fecha)

    def test_export_no_incluye_servicios_en_tratamiento(self):
        from main import es_servicio_bloqueado

        self.assertTrue(es_servicio_bloqueado("En tratamiento por Homeserve"))
        self.assertTrue(es_servicio_bloqueado("CANDADO servicio bloqueado"))
        self.assertFalse(es_servicio_bloqueado("C/Barco 1635 46024-VALENCIA"))

    def test_parsear_servicios_en_texto_lee_todos_los_ids(self):
        from main import parsear_servicios_texto

        texto = (
            "16033015|C/CL. GLORIES VALENCIANES 8 4 10 46133-MELIANA\n"
            "16029364|C FILOMENA+BERNET, 2 , BAJ 2 46138-RAFELBUNYOL\n"
            "16018743|C/CL/ VICENTE GALMES 34 1 1 46139-POBLA DE FARNALS, LA\n"
            "15914657|AVD BLASCO IBAÑEZ 18A 1 1 A 46136 MUSEROS VALENCIA 46136-MUSEROS\n"
            "16008003|avel-les, 46137, Valencia, España 46137\n"
            "16020450|C GORGOS, 11 , 13 B 46021-VALENCIA"
        )

        servicios = parsear_servicios_texto(texto)

        self.assertEqual(list(servicios.keys())[:3], ["16033015", "16029364", "16018743"])
        self.assertEqual(len(servicios), 6)
        self.assertIn("C/CL. GLORIES VALENCIANES 8 4 10 46133-MELIANA", servicios["16033015"])

    def test_parsear_servicios_html_no_pierde_direccion_clara(self):
        from main import parsear_servicios_texto

        html = (
            '<a href="https://www.clientes.homeserve.es/cgi-bin/fccgi.exe?w3exec=ver_servicioencurso&Servicio=15914657&Pag=1">15914657</a>'
            '<font color="#000000">AVD BLASCO IBAÑEZ 18A 1 1 A 46136 MUSEROS VALENCIA 46136-MUSEROS</font>'
            '<a href="https://www.clientes.homeserve.es/cgi-bin/fccgi.exe?w3exec=ver_servicioencurso&Servicio=16039424&Pag=1">16039424</a>'
            '<font color="#000000">C MAGDALENA, 111 , 1 4 46138-RAFELBUNYOL</font>'
        )

        servicios = parsear_servicios_texto(html)
        self.assertEqual(len(servicios), 2)
        self.assertIn("AVD BLASCO IBAÑEZ 18A 1 1 A 46136 MUSEROS VALENCIA 46136-MUSEROS", servicios["15914657"])
        self.assertIn("C MAGDALENA, 111 , 1 4 46138-RAFELBUNYOL", servicios["16039424"])

    def test_parsear_servicios_html_con_patron_real_homeserve(self):
        from main import parsear_servicios_texto

        html = '''
        <table>
        <tr>
        <td><a href="https://www.clientes.homeserve.es/cgi-bin/fccgi.exe?w3exec=ver_servicioencurso&Servicio=16039424&Pag=1">16039424</a></td>
        <td><font color="#000000">C MAGDALENA, 111 , 1 4 46138-RAFELBUNYOL</font></td>
        </tr>
        <tr>
        <td><a href="https://www.clientes.homeserve.es/cgi-bin/fccgi.exe?w3exec=ver_servicioencurso&Servicio=15914657&Pag=1">15914657</a></td>
        <td><font color="#000000">AVD BLASCO IBAÑEZ 18A 1 1 A 46136 MUSEROS VALENCIA 46136-MUSEROS</font></td>
        </tr>
        </table>
        '''

        servicios = parsear_servicios_texto(html)
        self.assertEqual(set(servicios.keys()), {"16039424", "15914657"})
        self.assertIn("C MAGDALENA, 111 , 1 4 46138-RAFELBUNYOL", servicios["16039424"])
        self.assertIn("AVD BLASCO IBAÑEZ 18A 1 1 A 46136 MUSEROS VALENCIA 46136-MUSEROS", servicios["15914657"])

    def test_parsear_servicios_html_toma_el_texto_visible_de_la_fila(self):
        from main import parsear_servicios_texto

        html = '''
        <table>
            <tr>
                <td><a href="https://www.clientes.homeserve.es/cgi-bin/fccgi.exe?w3exec=ver_servicioencurso&Servicio=16039424&Pag=1">16039424</a></td>
                <td>07/10/2026 07/10/2026 de 08:00 a 20:00</td>
            </tr>
            <tr>
                <td><a href="https://www.clientes.homeserve.es/cgi-bin/fccgi.exe?w3exec=ver_servicioencurso&Servicio=15914657&Pag=1">15914657</a></td>
                <td><font color="#000000">AVD BLASCO IBAÑEZ 18A 1 1 A 46136 MUSEROS VALENCIA 46136-MUSEROS</font></td>
            </tr>
        </table>
        '''

        servicios = parsear_servicios_texto(html)
        self.assertNotIn("16039424", servicios)
        self.assertIn("AVD BLASCO IBAÑEZ 18A 1 1 A 46136 MUSEROS VALENCIA 46136-MUSEROS", servicios["15914657"])

    def test_parsear_servicios_id_pipe_rechaza_horario_y_coge_direccion(self):
        from main import parsear_servicios_texto

        texto = (
            "16035845|C/CL. ESPIGOL 19 2 8 46980-PATERNA\n"
            "16033015|C/CL. GLORIES VALENCIANES 8 4 10 46133-MELIANA\n"
            "16039424|07/10/2026 07/10/2026 de 08:00 a 20:00\n"
        )

        servicios = parsear_servicios_texto(texto)
        self.assertEqual(servicios["16035845"], "C/CL. ESPIGOL 19 2 8 46980-PATERNA")
        self.assertEqual(servicios["16033015"], "C/CL. GLORIES VALENCIANES 8 4 10 46133-MELIANA")
        self.assertNotIn("16039424", servicios)

    def test_parsear_servicios_id_pipe_reconoce_el_bloque_completo_del_usuario(self):
        from main import parsear_servicios_texto

        texto = (
            "16035845|C/CL. ESPIGOL 19 2 8 46980-PATERNA\n"
            "16033015|C/CL. GLORIES VALENCIANES 8 4 10 46133-MELIANA\n"
            "16029364|C FILOMENA+BERNET, 2 , BAJ 2 46138-RAFELBUNYOL\n"
            "16018743|C/CL/ VICENTE GALMES 34 1 1 46139-POBLA DE FARNALS, LA\n"
            "15914657|AVD BLASCO IBAÑEZ 18A 1 1 A 46136 MUSEROS VALENCIA 46136-MUSEROS\n"
            "16020450|C GORGOS, 11 , 13 B 46021-VALENCIA\n"
            "16016046|C/ INGENIERO JOAQUIN BENLLOCH 00027 39 46006-VALENCIA\n"
            "16008003|Carrer Caravel-les, 46137, Valencia, España 46137\n"
            "15991779|AV/ BLASCO IBA?EZ 40A 3 2 9 46136-MUSEROS\n"
            "16005226|C/ REI JAUME I 00046 14 46135-ALBALAT DELS SORELLS\n"
            "16033892|C/ TRENCAT 32 20 46138-RAFELBU¥OL\n"
            "16014090|CL MAESTRO+RODRIGO, 36 , 2 2 . 46130-MASSAMAGRELL\n"
        )

        servicios = parsear_servicios_texto(texto)
        self.assertEqual(len(servicios), 12)
        self.assertEqual(list(servicios.keys())[:3], ["16035845", "16033015", "16029364"])
        self.assertIn("16014090", servicios)
        self.assertIn("15991779", servicios)

    def test_parsear_servicios_no_corta_en_cliente_ni_siniestros(self):
        from main import parsear_servicios_texto

        texto = (
            "16038937|C/Barco 1635 46024-VALENCIA En espera de Profesional por Pendiente de citar al cliente 06/10/2026 08/10/2026 08/10/2026 de 08:00 a 20:00 Repsol - Asistencias con cobertura\n"
            "16039424|C MAGDALENA, 111 , 1 4 46138-RAFELBUNYOL En espera de Profesional por Pendiente de citar al cliente 06/10/2026 07/10/2026 07/10/2026 de 08:00 a 20:00 LDA Siniestros\n"
        )

        servicios = parsear_servicios_texto(texto)
        self.assertEqual(len(servicios), 2)
        self.assertEqual(servicios["16038937"], "C/Barco 1635 46024-VALENCIA")
        self.assertEqual(servicios["16039424"], "C MAGDALENA, 111 , 1 4 46138-RAFELBUNYOL")

    def test_importar_ruta_acepta_bloque_concatenado_sin_saltos(self):
        from main import importar_ruta_desde_texto, obtener_ruta_diaria

        chat_id = "ruta_import_concatenada"
        texto = (
            "16035845|C/CL. ESPIGOL 19 2 8 46980-PATERNA "
            "16033015|C/CL. GLORIES VALENCIANES 8 4 10 46133-MELIANA "
            "16029364|C FILOMENA+BERNET, 2 , BAJ 2 46138-RAFELBUNYOL "
            "16039424|C MAGDALENA, 111 , 1 4 46138-RAFELBUNYOL "
            "16018743|C/CL/ VICENTE GALMES 34 1 1 46139-POBLA DE FARNALS, LA "
            "15914657|AVD BLASCO IBAÑEZ 18A 1 1 A 46136 MUSEROS VALENCIA 46136-MUSEROS "
            "16020450|C GORGOS, 11 , 13 B 46021-VALENCIA "
            "16016046|C/ INGENIERO JOAQUIN BENLLOCH 00027 39 46006-VALENCIA "
            "16038937|C/Barco 1635 46024-VALENCIA "
            "16008003|Carrer Caravel-les, 46137, Valencia, España 46137 "
            "15991779|AV/ BLASCO IBA?EZ 40A 3 2 9 46136-MUSEROS "
            "16005226|C/ REI JAUME I 00046 14 46135-ALBALAT DELS SORELLS "
            "16033892|C/ TRENCAT 32 20 46138-RAFELBU¥OL "
            "16014090|CL MAESTRO+RODRIGO, 36 , 2 2 . 46130-MASSAMAGRELL"
        )

        count = importar_ruta_desde_texto(chat_id, texto)
        rows = obtener_ruta_diaria(chat_id)

        self.assertEqual(count, 14)
        self.assertEqual({row["sid"] for row in rows}, {
            "16035845", "16033015", "16029364", "16039424", "16018743", "15914657",
            "16020450", "16016046", "16038937", "16008003", "15991779", "16005226",
            "16033892", "16014090"
        })

    def test_generar_ruta_recarga_desde_web_y_no_filtra_por_bloqueo(self):
        from main import generar_ruta_dia, guardar_ruta_diaria, exportar_ruta_dia

        chat_id = "ruta_refresco"
        servicios = {
            "16039424": "16039424 C/ LARGO 45 46003-VALENCIA",
            "16033015": "16033015 C/CL. GLORIES VALENCIANES 8 4 10 46133-MELIANA",
            "16029364": "16029364 C FILOMENA+BERNET, 2 , BAJ 2 46138-RAFELBUNYOL",
        }

        guardar_ruta_diaria(chat_id, "9999999", "Ruta vieja", fecha=datetime.now().date().isoformat(), orden=0)
        rows = generar_ruta_dia(chat_id, servicios, refrescar=True)
        self.assertEqual(len(rows), 3)
        self.assertEqual({row["sid"] for row in rows}, {"16039424", "16033015", "16029364"})

        with patch("main.homeserve.obtener_curso", return_value=servicios):
            text = exportar_ruta_dia(chat_id, refrescar=True)
        self.assertIn("16039424|", text)
        self.assertIn("16033015|", text)
        self.assertNotIn("9999999|", text)


if __name__ == "__main__":
    unittest.main()
