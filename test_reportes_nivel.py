"""Run with python -m unittest test_reportes_nivel in the project environment."""
import os
import sqlite3
import unittest
from unittest.mock import patch

from flask import Flask
import reportes_nivel as modulo


class ReportesNivelTest(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.app.secret_key = 'test-secret-key-only-' + 'x' * 32
        self.env = patch.dict(os.environ, {
            'REPORT_PASSWORD': 'integral-test', 'ADMIN_PASSWORD': 'admin-test',
            'REPORT_LICENCIATURA_PASSWORD': 'lic-test',
            'REPORT_POSGRADO_PASSWORD': 'pos-test',
            'REPORT_PREPARATORIA_PASSWORD': 'pre-test',
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.app.add_url_rule('/', 'portal_reportes', lambda: 'portal')
        modulo.registrar_reportes_nivel(
            self.app, lambda rows, users: {'rows': rows, 'users': users},
            lambda tipo, data: data, lambda: True)
        self.client = self.app.test_client()
        self.reader = patch.object(modulo, 'leer_datos_nivel', side_effect=lambda label: ([label], [label]))
        self.read = self.reader.start()
        self.addCleanup(self.reader.stop)

    def login(self, nivel, password):
        # Use a known CSRF token without depending on HTML rendering.
        with self.client.session_transaction() as session:
            session['csrf_nivel_' + nivel] = 'csrf-test'
        return self.client.post('/' + nivel + '/login', data={'password': password, 'csrf': 'csrf-test'})

    def test_scopes(self):
        self.assertEqual(self.client.get('/api/reportes/posgrado').status_code, 401)
        self.assertEqual(self.login('posgrado', 'pos-test').status_code, 302)
        self.assertEqual(self.client.get('/api/reportes/posgrado').json['users'], ['POSGRADO'])
        self.assertEqual(self.client.get('/api/reportes/preparatoria').status_code, 401)
        self.assertEqual(self.client.get('/api/reportes/licenciatura').status_code, 401)
        self.assertEqual(self.read.call_count, 1)
        with self.client.session_transaction() as session:
            self.assertNotIn('report_logged_in', session)
            self.assertNotIn('admin_logged_in', session)
        self.assertIn('no-store', self.client.get('/api/reportes/posgrado').headers['Cache-Control'])
        self.client.post('/posgrado/logout')
        self.assertEqual(self.client.get('/api/reportes/posgrado').status_code, 401)

    def test_password_rotation_and_database_error(self):
        self.login('preparatoria', 'pre-test')
        self.read.side_effect = RuntimeError('db test')
        self.assertEqual(self.client.get('/api/reportes/preparatoria').status_code, 503)
        with patch.dict(os.environ, {'REPORT_PREPARATORIA_PASSWORD': 'new-test-password'}):
            self.assertEqual(self.client.get('/api/reportes/preparatoria').status_code, 401)

    def test_sql_filters(self):
        conn = sqlite3.connect(':memory:')
        conn.row_factory = sqlite3.Row
        conn.executescript('''
        CREATE TABLE personas (persona_key TEXT, tipo TEXT, activo INT, es_base INT);
        CREATE TABLE usuarios_base (persona_key TEXT,tipo TEXT,id_externo TEXT,nombre TEXT,correo TEXT,carrera TEXT,division TEXT,materia_linea INT);
        CREATE TABLE etiquetas_maestros (persona_key TEXT,etiqueta TEXT);
        CREATE TABLE capacitaciones (persona_key TEXT,tipo TEXT,curso TEXT,modalidad TEXT,fecha_actualizacion TEXT,fuente TEXT,archivo_origen TEXT,actualizado_en TEXT);
        INSERT INTO personas VALUES ('a','maestro',1,1),('b','maestro',1,1),('c','maestro',0,1),('d','alumno',1,1),('e','maestro',1,1);
        INSERT INTO usuarios_base VALUES ('a','maestro','1','A','a@test','C','D',0),('b','maestro','2','B','b@test','C','D',0),('c','maestro','3','C','c@test','C','D',0),('d','alumno','4','D','d@test','C','D',0),('e','maestro','','E','e@test','C','D',0);
        INSERT INTO etiquetas_maestros VALUES ('a','POSGRADO'),('a','LICENCIATURA'),('b','PREPARATORIA'),('c','POSGRADO'),('d','POSGRADO'),('e','POSGRADO');
        INSERT INTO capacitaciones SELECT persona_key,tipo,'CANVAS 1','En línea','2026-11-30','','','2026-11-30' FROM usuarios_base WHERE persona_key != 'e';
        INSERT INTO capacitaciones VALUES ('unlisted','maestro','CANVAS 1','En línea','2026-11-30','','','2026-11-30');
        ''')
        for label, expected_users, expected_rows in [('POSGRADO', {'a','e'}, {'a'}), ('LICENCIATURA', {'a'}, {'a'}), ('PREPARATORIA', {'b'}, {'b'}), ('UNKNOWN', set(), set())]:
            params = {'etiqueta': label}
            padron = conn.execute(modulo.PADRON_SQL, params).fetchall()
            caps = conn.execute(modulo.CAPACITACIONES_SQL, params).fetchall()
            self.assertEqual({x['persona_key'] for x in padron}, expected_users)
            self.assertEqual({x['persona_key'] for x in caps}, expected_rows)
            rows, users = modulo.preparar_datos(padron, caps, label, lambda x: str(x or ''), lambda x: str(x or '').lower(), lambda x: x)
            self.assertEqual(len(users), len(expected_users))
            self.assertEqual(len(rows), len(expected_rows))
        conn.close()


if __name__ == '__main__':
    unittest.main()
