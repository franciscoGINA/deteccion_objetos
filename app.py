

from flask import Flask, render_template, Response, jsonify, request
import cv2
import sqlite3
import threading
import time

from datetime import datetime
from collections import Counter, defaultdict
from ultralytics import YOLO


app = Flask(__name__)


# ==========================================
# 1. CONFIGURACION GENERAL
# ==========================================

DB_NAME = "database.db"

model = YOLO("yolov8n.pt")

contadores = Counter()

camera_lock = threading.Lock()
config_lock = threading.Lock()

latest_frame = None
camera_status = False

settings = {
    "confidence": 0.50,
    "camera_index": 0
}


# ==========================================
# 2. CONEXION A BASE DE DATOS
# ==========================================

def get_db():

    conn = sqlite3.connect(DB_NAME, timeout=10)

    conn.row_factory = sqlite3.Row

    return conn


# ==========================================
# 3. CREAR TABLAS
# ==========================================

def init_db():

    conn = get_db()

    conn.execute("""
        CREATE TABLE IF NOT EXISTS detections (

            id INTEGER PRIMARY KEY AUTOINCREMENT,
            fecha TEXT NOT NULL,
            hora TEXT NOT NULL,
            objeto TEXT NOT NULL,
            cantidad INTEGER NOT NULL,
            confianza REAL NOT NULL

        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS settings (

            id INTEGER PRIMARY KEY,
            confidence REAL NOT NULL,
            camera_index INTEGER NOT NULL

        )
    """)

    conn.execute("""
        INSERT OR IGNORE INTO settings
        (id, confidence, camera_index)
        VALUES (1, 0.50, 0)
    """)

    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_detection_fecha
        ON detections(fecha)
    """)

    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_detection_objeto
        ON detections(objeto)
    """)

    conn.commit()

    conn.close()

    print("Base de datos iniciada correctamente.")


# ==========================================
# 4. CARGAR CONFIGURACION
# ==========================================

def load_settings():

    global settings

    conn = get_db()

    row = conn.execute("""
        SELECT *
        FROM settings
        WHERE id = 1
    """).fetchone()

    conn.close()

    if row:

        with config_lock:

            settings["confidence"] = row["confidence"]

            settings["camera_index"] = row["camera_index"]

    print("Configuracion cargada correctamente.")


# ==========================================
# 5. GUARDAR DETECCIONES
# ==========================================

def save_detection(objeto, cantidad, confianza):

    now = datetime.now()

    conn = get_db()

    conn.execute("""
        INSERT INTO detections
        (fecha, hora, objeto, cantidad, confianza)

        VALUES (?, ?, ?, ?, ?)
    """, (

        now.strftime("%Y-%m-%d"),

        now.strftime("%H:%M:%S"),

        objeto,

        cantidad,

        confianza

    ))

    conn.commit()

    conn.close()


# ==========================================
# 6. MOTOR DE DETECCION YOLO
# ==========================================

def camera_worker():

    global latest_frame
    global camera_status

    cap = None

    active_camera = None

    last_saved = defaultdict(float)

    failed_reads = 0

    while True:

        # Obtener configuracion actual

        with config_lock:

            camera_index = settings["camera_index"]

            confidence = settings["confidence"]

        # Comprobar si cambio la camara

        if active_camera != camera_index:

            if cap is not None:

                cap.release()

            cap = None

            active_camera = camera_index

            failed_reads = 0

            with camera_lock:

                camera_status = False

                latest_frame = None

        # Abrir camara

        if cap is None:

            cap = cv2.VideoCapture(camera_index)

            if not cap.isOpened():

                print("No se pudo abrir la camara.")

                with camera_lock:

                    camera_status = False

                    latest_frame = None

                cap.release()

                cap = None

                time.sleep(2)

                continue

            print("Camara conectada correctamente.")

        # Leer imagen

        success, frame = cap.read()

        if not success:

            failed_reads += 1

            with camera_lock:

                camera_status = False

            if failed_reads >= 5:

                print("Error de lectura. Reconectando camara.")

                cap.release()

                cap = None

                active_camera = None

                failed_reads = 0

            time.sleep(0.2)

            continue

        failed_reads = 0

        with camera_lock:

            camera_status = True

        # Procesar imagen con YOLO

        try:

            results = model(
                frame,
                verbose=False,
                conf=confidence
            )

            frame_contadores = Counter()

            confianzas = defaultdict(list)

            # Analizar objetos encontrados

            for result in results:

                for box in result.boxes:

                    clase_id = int(box.cls[0])

                    clase = model.names[clase_id]

                    conf = float(box.conf[0])

                    frame_contadores[clase] += 1

                    confianzas[clase].append(conf)

            # Actualizar contadores actuales

            with camera_lock:

                contadores.clear()

                contadores.update(frame_contadores)

            # Guardar detecciones cada 5 segundos
            # por categoria, mientras existan objetos

            now = time.time()

            for objeto, cantidad in frame_contadores.items():

                if now - last_saved[objeto] >= 5:

                    promedio = sum(
                        confianzas[objeto]
                    ) / len(confianzas[objeto])

                    save_detection(
                        objeto,
                        cantidad,
                        promedio
                    )

                    last_saved[objeto] = now

            # Dibujar resultados YOLO

            annotated = results[0].plot()

            ret, buffer = cv2.imencode(
                ".jpg",
                annotated
            )

            if ret:

                with camera_lock:

                    latest_frame = buffer.tobytes()

        except Exception as error:

            print("Error en procesamiento YOLO:", error)

            time.sleep(0.2)

    if cap is not None:

        cap.release()


# ==========================================
# 7. TRANSMISION DE VIDEO
# ==========================================

def gen_frames():

    while True:

        with camera_lock:

            frame = latest_frame

        if frame is None:

            time.sleep(0.1)

            continue

        yield (

            b"--frame\r\n"

            b"Content-Type: image/jpeg\r\n\r\n"

            + frame +

            b"\r\n"

        )


@app.route("/video_feed")
def video_feed():

    return Response(
        gen_frames(),
        mimetype="multipart/x-mixed-replace; boundary=frame"
    )


# ==========================================
# 8. PAGINA PRINCIPAL
# ==========================================

@app.route("/")
def index():

    return render_template("index.html")


# ==========================================
# 9. ESTADISTICAS EN VIVO
# ==========================================

@app.route("/stats")
def stats():

    with camera_lock:

        data = dict(contadores)

    return jsonify(data)


@app.route("/api/live")
def api_live():

    with camera_lock:

        data = dict(contadores)

        status = camera_status

    return jsonify({

        "detections": data,

        "camera_status": status

    })


# ==========================================
# 10. ESTADISTICAS HISTORICAS
# ==========================================

@app.route("/api/stats")
def api_stats():

    conn = get_db()

    # Total de detecciones registradas

    total = conn.execute("""
        SELECT COALESCE(SUM(cantidad), 0)
        FROM detections
    """).fetchone()[0]

    # Cantidad de categorias diferentes

    categories = conn.execute("""
        SELECT COUNT(DISTINCT objeto)
        FROM detections
    """).fetchone()[0]

    # Total por categoria

    rows = conn.execute("""
        SELECT objeto, SUM(cantidad) AS total

        FROM detections

        GROUP BY objeto

        ORDER BY total DESC
    """).fetchall()

    by_category = {

        row["objeto"]: row["total"]

        for row in rows

    }

    # Actividad de los ultimos 7 dias con registros

    daily = conn.execute("""
        SELECT fecha, SUM(cantidad) AS total

        FROM detections

        GROUP BY fecha

        ORDER BY fecha DESC

        LIMIT 7
    """).fetchall()

    conn.close()

    return jsonify({

        "total_objects": total,

        "category_count": categories,

        "by_category": by_category,

        "daily": [

            {

                "fecha": row["fecha"],

                "total": row["total"]

            }

            for row in reversed(daily)

        ]

    })


# ==========================================
# 11. HISTORIAL DE DETECCIONES
# ==========================================

@app.route("/api/history")
def api_history():

    # Cantidad maxima de registros

    limit = request.args.get(
        "limit",
        100,
        type=int
    )

    limit = max(1, min(limit, 500))

    # Filtros

    objeto = request.args.get("objeto", "")

    fecha = request.args.get("fecha", "")

    # Consulta SQL

    query = """
        SELECT *

        FROM detections

        WHERE 1 = 1
    """

    params = []

    # Filtrar por objeto

    if objeto:

        query += " AND objeto = ?"

        params.append(objeto)

    # Filtrar por fecha

    if fecha:

        query += " AND fecha = ?"

        params.append(fecha)

    # Ordenar registros

    query += " ORDER BY id DESC LIMIT ?"

    params.append(limit)

    conn = get_db()

    rows = conn.execute(
        query,
        params
    ).fetchall()

    conn.close()

    return jsonify([

        dict(row)

        for row in rows

    ])


# ==========================================
# 12. CONFIGURACION DEL SISTEMA
# ==========================================

@app.route("/api/settings", methods=["GET", "POST"])
def api_settings():

    global settings

    # Consultar configuracion

    if request.method == "GET":

        with config_lock:

            data = dict(settings)

        return jsonify(data)

    # Recibir nueva configuracion

    data = request.get_json(silent=True) or {}

    try:

        with config_lock:

            current_confidence = settings["confidence"]

            current_camera = settings["camera_index"]

        confidence = float(
            data.get(
                "confidence",
                current_confidence
            )
        )

        camera_index = int(
            data.get(
                "camera_index",
                current_camera
            )
        )

        # Validar confianza

        if not 0.10 <= confidence <= 0.95:

            return jsonify({

                "error": "La confianza debe estar entre 10% y 95%"

            }), 400

        # Validar indice de camara

        if not 0 <= camera_index <= 10:

            return jsonify({

                "error": "Indice de camara no valido"

            }), 400

        # Guardar en SQLite

        conn = get_db()

        conn.execute("""

            UPDATE settings

            SET confidence = ?, camera_index = ?

            WHERE id = 1

        """, (

            confidence,

            camera_index

        ))

        conn.commit()

        conn.close()

        # Actualizar configuracion activa

        with config_lock:

            settings["confidence"] = confidence

            settings["camera_index"] = camera_index

        return jsonify({

            "success": True,

            "confidence": confidence,

            "camera_index": camera_index

        })

    except (ValueError, TypeError):

        return jsonify({

            "error": "Configuracion no valida"

        }), 400


# ==========================================
# 13. INICIAR APLICACION
# ==========================================

if __name__ == "__main__":

    # Crear base de datos

    init_db()

    # Recuperar configuracion

    load_settings()

    # Iniciar motor de deteccion en segundo plano

    worker = threading.Thread(

        target=camera_worker,

        daemon=True

    )

    worker.start()

    # Iniciar servidor Flask

    print("--------------------------------")

    print("VISION AI INICIADO")

    print("--------------------------------")

    app.run(

        debug=False,

        threaded=True,

        use_reloader=False

    )

