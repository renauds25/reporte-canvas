"""Accesos de solo lectura por nivel. No usa la caché integral ni el CSV de respaldo."""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets

from flask import abort, jsonify, redirect, render_template, request, session, url_for

NIVELES = {
    "licenciatura": ("Licenciatura", "LICENCIATURA", "REPORT_LICENCIATURA_PASSWORD"),
    "posgrado": ("Posgrado", "POSGRADO", "REPORT_POSGRADO_PASSWORD"),
    "preparatoria": ("Preparatoria", "PREPARATORIA", "REPORT_PREPARATORIA_PASSWORD"),
}

# Both queries authorize by the exact persistent identity; no name/email fallback.
PADRON_SQL = """
SELECT DISTINCT u.persona_key, u.id_externo, u.nombre, u.correo,
       u.carrera, u.division, u.materia_linea
FROM usuarios_base u
JOIN personas p ON p.persona_key = u.persona_key
JOIN etiquetas_maestros e ON e.persona_key = u.persona_key
WHERE u.tipo = 'maestro' AND p.tipo = 'maestro'
  AND p.activo = 1 AND p.es_base = 1 AND e.etiqueta = :etiqueta
ORDER BY u.nombre
"""
CAPACITACIONES_SQL = """
SELECT c.persona_key, c.curso, c.modalidad, c.fecha_actualizacion,
       c.fuente, c.archivo_origen
FROM capacitaciones c
JOIN personas p ON p.persona_key = c.persona_key
JOIN etiquetas_maestros e ON e.persona_key = c.persona_key
WHERE c.tipo = 'maestro' AND p.tipo = 'maestro'
  AND p.activo = 1 AND p.es_base = 1 AND e.etiqueta = :etiqueta
  AND EXISTS (SELECT 1 FROM usuarios_base u
              WHERE u.persona_key = c.persona_key AND u.tipo = 'maestro')
ORDER BY c.fecha_actualizacion DESC, c.actualizado_en DESC
"""


def preparar_datos(padron, capacitaciones, etiqueta, limpiar, normalizar_correo, fecha_para_reporte):
    usuarios = {}
    ids = set()
    correos = set()
    for fila in padron:
        key = fila["persona_key"]
        user = {
            "id": limpiar(fila["id_externo"]), "nombre": limpiar(fila["nombre"]),
            "correo": normalizar_correo(fila["correo"]),
            "carrera": limpiar(fila["carrera"]) or "No disponible",
            "division": limpiar(fila["division"]) or "No disponible",
            "ml": "1" if fila["materia_linea"] else "0",
            "materia_linea": bool(fila["materia_linea"]),
            "etiquetas": [etiqueta],
        }
        # The shared report builder resolves by ID/email. Refuse ambiguous identities.
        if (not user["id"] and not user["correo"]) or key in usuarios:
            raise ValueError("Identidad de padrón ambigua o incompleta")
        if (user["id"] and user["id"] in ids) or (user["correo"] and user["correo"] in correos):
            raise ValueError("Identificador duplicado en padrón de nivel")
        if user["id"]:
            ids.add(user["id"])
        if user["correo"]:
            correos.add(user["correo"])
        usuarios[key] = user
    rows = []
    for fila in capacitaciones:
        user = usuarios.get(fila["persona_key"])
        if user is None:
            continue
        curso, modalidad = limpiar(fila["curso"]), limpiar(fila["modalidad"])
        if not curso or not modalidad:
            continue
        rows.append({**user, "curso": curso, "modalidad": modalidad,
                     "fecha_actualizacion": fecha_para_reporte(fila["fecha_actualizacion"]),
                     "origen": limpiar(fila["fuente"]), "archivo_origen": limpiar(fila["archivo_origen"])})
    return rows, list(usuarios.values())


def leer_datos_nivel(etiqueta):
    from database_mysql import crear_engine_mysql, ejecutar, limpiar, normalizar_correo, fecha_para_reporte
    engine = crear_engine_mysql()
    try:
        with engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn:
            with conn.begin():
                params = {"etiqueta": etiqueta}
                padron = ejecutar(conn, PADRON_SQL, params).mappings().all()
                capacitaciones = ejecutar(conn, CAPACITACIONES_SQL, params).mappings().all()
        return preparar_datos(padron, capacitaciones, etiqueta, limpiar, normalizar_correo, fecha_para_reporte)
    finally:
        engine.dispose()


def registrar_reportes_nivel(app, construir_reporte, actualizar_timestamp, mysql_configurada):
    def nivel_config(nivel):
        if nivel not in NIVELES:
            abort(404)
        return NIVELES[nivel]

    def password_nivel(nivel):
        _, _, variable = nivel_config(nivel)
        password = os.getenv(variable, "")
        secret = app.secret_key
        otros = [os.getenv("REPORT_PASSWORD", ""), os.getenv("ADMIN_PASSWORD", "")]
        otros += [os.getenv(v[2], "") for k, v in NIVELES.items() if k != nivel]
        if not password or password in otros or not secret or len(secret) < 32 or secret == "cambia-esta-clave-en-produccion":
            return None
        return password

    def marca(nivel, password):
        secret = app.secret_key
        if isinstance(secret, str):
            secret = secret.encode("utf-8")
        return hmac.new(secret, ("reporte-nivel:" + nivel + ":" + password).encode("utf-8"), hashlib.sha256).hexdigest()

    def autorizado(nivel):
        password = password_nivel(nivel)
        actual = session.get("report_scope_" + nivel, "")
        return bool(password and isinstance(actual, str) and hmac.compare_digest(actual, marca(nivel, password)))

    @app.after_request
    def no_cache_reportes_nivel(response):
        if request.endpoint in {"reporte_nivel", "login_nivel", "logout_nivel", "api_reporte_nivel"}:
            response.headers["Cache-Control"] = "private, no-store, max-age=0"
            response.headers["Vary"] = "Cookie"
        return response

    @app.get("/<nivel>")
    def reporte_nivel(nivel):
        titulo, _, _ = nivel_config(nivel)
        if not autorizado(nivel):
            return redirect(url_for("login_nivel", nivel=nivel))
        return render_template("index.html", nivel_reporte=nivel, titulo_nivel=titulo,
                               endpoint_reporte=url_for("api_reporte_nivel", nivel=nivel))

    @app.route("/<nivel>/login", methods=["GET", "POST"])
    def login_nivel(nivel):
        titulo, _, _ = nivel_config(nivel)
        password = password_nivel(nivel)
        if not password:
            return render_template("login_nivel.html", titulo=titulo, no_disponible=True), 503
        error = None
        csrf_key = "csrf_nivel_" + nivel
        if request.method == "POST":
            csrf = session.pop(csrf_key, "")
            if not csrf or not hmac.compare_digest(csrf.encode("utf-8"), request.form.get("csrf", "").encode("utf-8")):
                abort(400)
            if hmac.compare_digest(password.encode("utf-8"), request.form.get("password", "").encode("utf-8")):
                session["report_scope_" + nivel] = marca(nivel, password)
                return redirect(url_for("reporte_nivel", nivel=nivel))
            error = "Contraseña incorrecta para este reporte."
        session[csrf_key] = secrets.token_urlsafe(32)
        return render_template("login_nivel.html", titulo=titulo, error=error, csrf=session[csrf_key])

    @app.post("/<nivel>/logout")
    def logout_nivel(nivel):
        nivel_config(nivel)
        session.pop("report_scope_" + nivel, None)
        return redirect(url_for("portal_reportes"))

    @app.get("/api/reportes/<nivel>")
    def api_reporte_nivel(nivel):
        _, etiqueta, _ = nivel_config(nivel)
        if not autorizado(nivel):
            return jsonify(error="Acceso no autorizado."), 401
        if not mysql_configurada():
            return jsonify(error="Reporte temporalmente no disponible."), 503
        try:
            rows, users = leer_datos_nivel(etiqueta)
            # Recompute all counts using ONLY authorized users and rows.
            reporte = construir_reporte(rows, users)
            return jsonify(actualizar_timestamp("maestro", reporte))
        except Exception:
            app.logger.exception("Error al consultar reporte de nivel %s", nivel)
            return jsonify(error="Reporte temporalmente no disponible."), 503
