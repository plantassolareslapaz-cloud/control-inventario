from fastapi import FastAPI, HTTPException, Header, Depends
import hmac
from urllib.parse import unquote
from fastapi.middleware.cors import CORSMiddleware
import psycopg2
from psycopg2.extras import RealDictCursor  # 👈 Para que nos regrese diccionarios limpios como hacía SQLite
import qrcode
import os
from pydantic import BaseModel
from typing import Optional
from dotenv import load_dotenv

load_dotenv()

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

DB_URL = os.getenv("DATABASE_URL")
# Contraseña para MODIFICAR el inventario. Vive solo en Render (variable
# ADMIN_PASSWORD), nunca en la página. Consultar no la necesita.
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD")
if not ADMIN_PASSWORD:
    raise ValueError("⚠️ Falta la variable ADMIN_PASSWORD en el entorno")


def requiere_password(x_admin_password: Optional[str] = Header(None)):
    """Toda ruta que modifica datos pide la contraseña en el encabezado
    X-Admin-Password. La página la manda codificada (por si trae acentos)."""
    recibida = unquote(x_admin_password or "")
    if not recibida or not hmac.compare_digest(recibida.encode(), ADMIN_PASSWORD.encode()):
        raise HTTPException(status_code=403, detail="Contraseña incorrecta")

# Almacén al que se asignan los productos que todavía no tienen ninguno.
# Al arrancar por primera vez con esta versión, ahí queda todo lo que ya existía.
ALMACEN_INICIAL = "Bodega La Paz"

if not DB_URL:
    raise ValueError("⚠️ Falta la variable DATABASE_URL en el entorno local")


def init_db():
    with psycopg2.connect(DB_URL) as conn:
        # 1. Tabla de productos (catálogo). La columna "existencia" se conserva
        #    como el TOTAL de todos los almacenes, porque la cotizadora la lee.
        with conn.cursor() as cursor:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS productos (
                    codigo TEXT PRIMARY KEY,
                    familia TEXT,
                    marca TEXT,
                    descripcion TEXT NOT NULL,
                    estatus TEXT,
                    existencia INTEGER DEFAULT 0,
                    unidad TEXT,
                    ubicacion TEXT,
                    ultimo_costo REAL DEFAULT 0.0,
                    moneda TEXT,
                    precio_mayoreo REAL DEFAULT 0.0,
                    precio_publico REAL DEFAULT 0.0,
                    ultima_actualizacion TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                )
            """)
        conn.commit()

        # 2. Ajuste viejo de la columna de fecha. Va en su propia transacción
        #    para que, si falla, no tumbe lo que sigue.
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    ALTER TABLE productos
                    ALTER COLUMN ultima_actualizacion TYPE TIMESTAMP WITH TIME ZONE;
                """)
            conn.commit()
        except Exception as e:
            conn.rollback()
            print("La columna ya estaba actualizada o hubo un detalle:", e)

        # 3. Almacenes y existencias por almacén
        with conn.cursor() as cursor:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS almacenes (
                    id SERIAL PRIMARY KEY,
                    nombre TEXT UNIQUE NOT NULL
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS existencias (
                    codigo TEXT NOT NULL REFERENCES productos(codigo) ON DELETE CASCADE ON UPDATE CASCADE,
                    id_almacen INTEGER NOT NULL REFERENCES almacenes(id),
                    existencia INTEGER NOT NULL DEFAULT 0,
                    ubicacion TEXT DEFAULT '',
                    PRIMARY KEY (codigo, id_almacen)
                )
            """)
            # El almacén inicial solo se crea si no hay ninguno. Así, si después
            # lo borras o lo cambias, no vuelve a aparecer al reiniciar el servidor.
            cursor.execute("SELECT COUNT(*) FROM almacenes")
            if cursor.fetchone()[0] == 0:
                cursor.execute("INSERT INTO almacenes (nombre) VALUES (%s)", (ALMACEN_INICIAL,))
            id_defecto = almacen_por_defecto(cursor)
            # Todo producto que no esté en ningún almacén pasa al almacén por defecto,
            # con la existencia y ubicación que tenía.
            cursor.execute("""
                INSERT INTO existencias (codigo, id_almacen, existencia, ubicacion)
                SELECT p.codigo, %s, GREATEST(COALESCE(p.existencia, 0), 0), COALESCE(p.ubicacion, '')
                FROM productos p
                WHERE NOT EXISTS (SELECT 1 FROM existencias e WHERE e.codigo = p.codigo)
            """, (id_defecto,))
            if cursor.rowcount:
                print(f"✅ {cursor.rowcount} productos asignados al almacén {id_defecto}")
            # El total de cada producto (lo que lee la cotizadora) = suma de sus almacenes.
            # Solo cambia los que no cuadran y no mueve la fecha de última actualización.
            cursor.execute("""
                UPDATE productos p
                SET existencia = t.total
                FROM (
                    SELECT p2.codigo, COALESCE(SUM(e.existencia), 0) AS total
                    FROM productos p2
                    LEFT JOIN existencias e ON e.codigo = p2.codigo
                    GROUP BY p2.codigo
                ) t
                WHERE t.codigo = p.codigo AND p.existencia IS DISTINCT FROM t.total
            """)
        conn.commit()



# ---------- Utilidades ----------

def recalcular_total(cursor, codigo):
    """Deja en productos.existencia la suma de todos los almacenes."""
    cursor.execute("""
        UPDATE productos
        SET existencia = COALESCE((SELECT SUM(existencia) FROM existencias WHERE codigo = %s), 0),
            ultima_actualizacion = NOW()
        WHERE codigo = %s
    """, (codigo, codigo))


def almacen_por_defecto(cursor):
    """Id del almacén inicial; si no existe, el primero que haya."""
    cursor.execute("SELECT id FROM almacenes WHERE nombre = %s", (ALMACEN_INICIAL,))
    row = cursor.fetchone()
    if row:
        return row[0]
    cursor.execute("SELECT id FROM almacenes ORDER BY id LIMIT 1")
    row = cursor.fetchone()
    return row[0] if row else None


init_db()


# ---------- Modelos de datos ----------

class Producto(BaseModel):
    codigo: str
    familia: Optional[str] = ""
    marca: Optional[str] = ""
    descripcion: str
    estatus: Optional[str] = ""
    existencia: Optional[int] = 0          # Existencia inicial en el almacén elegido
    unidad: Optional[str] = ""
    ubicacion: Optional[str] = ""          # Ubicación dentro del almacén elegido
    ultimo_costo: Optional[float] = 0.0
    moneda: Optional[str] = ""
    precio_mayoreo: Optional[float] = 0.0
    precio_publico: Optional[float] = 0.0
    id_almacen: Optional[int] = None       # Si no viene, se usa el almacén inicial


class Movimiento(BaseModel):
    id: str
    cantidad: int
    id_almacen: Optional[int] = None       # Si no viene, se usa el almacén inicial


class AlmacenNuevo(BaseModel):
    nombre: str


# ---------- Almacenes ----------

@app.get("/almacenes")
def listar_almacenes():
    with psycopg2.connect(DB_URL) as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("SELECT id, nombre FROM almacenes ORDER BY id")
            return list(cursor.fetchall())


@app.post("/almacenes", dependencies=[Depends(requiere_password)])
def crear_almacen(datos: AlmacenNuevo):
    nombre = (datos.nombre or "").strip()
    if not nombre:
        raise HTTPException(status_code=400, detail="El nombre del almacén es obligatorio")
    with psycopg2.connect(DB_URL) as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute("SELECT 1 FROM almacenes WHERE LOWER(nombre) = LOWER(%s)", (nombre,))
            if cursor.fetchone():
                raise HTTPException(status_code=400, detail="Ya existe un almacén con ese nombre")
            cursor.execute("INSERT INTO almacenes (nombre) VALUES (%s) RETURNING id, nombre", (nombre,))
            nuevo = cursor.fetchone()
        conn.commit()
    return nuevo


@app.delete("/almacenes/{id_almacen}", dependencies=[Depends(requiere_password)])
def eliminar_almacen(id_almacen: int):
    with psycopg2.connect(DB_URL) as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT nombre FROM almacenes WHERE id = %s", (id_almacen,))
            row = cursor.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Almacén no encontrado")
            nombre = row[0]

            cursor.execute("SELECT COUNT(*) FROM almacenes")
            if cursor.fetchone()[0] <= 1:
                raise HTTPException(status_code=400, detail="No puedes borrar el único almacén")

            # No se borra un almacén que todavía tenga mercancía
            cursor.execute("""
                SELECT COUNT(*), COALESCE(SUM(existencia), 0)
                FROM existencias WHERE id_almacen = %s AND existencia > 0
            """, (id_almacen,))
            productos_con_stock, unidades = cursor.fetchone()
            if productos_con_stock:
                raise HTTPException(
                    status_code=400,
                    detail=f"{nombre} todavía tiene {unidades} unidades en {productos_con_stock} productos. "
                           f"Pásalas a otro almacén o déjalas en 0 antes de borrarlo.",
                )

            # Solo quedan filas en 0: se borran junto con el almacén
            cursor.execute("DELETE FROM existencias WHERE id_almacen = %s", (id_almacen,))
            cursor.execute("DELETE FROM almacenes WHERE id = %s", (id_almacen,))
        conn.commit()
    return {"status": f"Almacén {nombre} eliminado"}


# ---------- Productos ----------

@app.post("/productos", dependencies=[Depends(requiere_password)])
def crear_producto(producto: Producto):
    try:
        with psycopg2.connect(DB_URL) as conn:
            with conn.cursor() as cursor:
                id_alm = producto.id_almacen or almacen_por_defecto(cursor)
                cursor.execute("SELECT 1 FROM almacenes WHERE id = %s", (id_alm,))
                if not cursor.fetchone():
                    raise HTTPException(status_code=400, detail="El almacén elegido no existe")

                existencia = max(0, producto.existencia or 0)
                cursor.execute("""
                    INSERT INTO productos (codigo, familia, marca, descripcion, estatus, existencia, unidad, ubicacion, ultimo_costo, moneda, precio_mayoreo, precio_publico)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """, (producto.codigo, producto.familia, producto.marca, producto.descripcion, producto.estatus,
                      existencia, producto.unidad, producto.ubicacion, producto.ultimo_costo, producto.moneda,
                      producto.precio_mayoreo, producto.precio_publico))
                cursor.execute("""
                    INSERT INTO existencias (codigo, id_almacen, existencia, ubicacion)
                    VALUES (%s, %s, %s, %s)
                """, (producto.codigo, id_alm, existencia, producto.ubicacion or ""))
                recalcular_total(cursor, producto.codigo)
            conn.commit()

        os.makedirs("qrs", exist_ok=True)
        qr_img = qrcode.make(producto.codigo)
        qr_img.save(f"qrs/{producto.codigo}.png")

        return {"status": "Producto registrado y QR generado"}
    except psycopg2.IntegrityError:  # Código duplicado
        raise HTTPException(status_code=400, detail="El Código del producto ya existe")


@app.post("/movimiento", dependencies=[Depends(requiere_password)])
def registrar_movimiento(movimiento: Movimiento):
    with psycopg2.connect(DB_URL) as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT descripcion FROM productos WHERE codigo = %s", (movimiento.id,))
            row = cursor.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Producto no encontrado")
            descripcion = row[0]

            id_alm = movimiento.id_almacen or almacen_por_defecto(cursor)
            cursor.execute("SELECT nombre FROM almacenes WHERE id = %s", (id_alm,))
            alm = cursor.fetchone()
            if not alm:
                raise HTTPException(status_code=404, detail="Almacén no encontrado")
            nombre_almacen = alm[0]

            # FOR UPDATE: si dos personas mueven el mismo producto a la vez, la
            # segunda espera a que termine la primera y no se pisan los números.
            cursor.execute("""
                SELECT existencia FROM existencias
                WHERE codigo = %s AND id_almacen = %s
                FOR UPDATE
            """, (movimiento.id, id_alm))
            fila = cursor.fetchone()
            stock_actual = (fila[0] or 0) if fila else 0
            nuevo_stock = stock_actual + movimiento.cantidad

            if nuevo_stock < 0:
                raise HTTPException(
                    status_code=400,
                    detail=f"Stock insuficiente para {descripcion} en {nombre_almacen} (hay {stock_actual})",
                )

            if fila:
                cursor.execute("""
                    UPDATE existencias SET existencia = %s
                    WHERE codigo = %s AND id_almacen = %s
                """, (nuevo_stock, movimiento.id, id_alm))
            else:
                # Primera entrada de este producto en este almacén
                cursor.execute("""
                    INSERT INTO existencias (codigo, id_almacen, existencia, ubicacion)
                    VALUES (%s, %s, %s, '')
                """, (movimiento.id, id_alm, nuevo_stock))

            recalcular_total(cursor, movimiento.id)
            cursor.execute("SELECT existencia FROM productos WHERE codigo = %s", (movimiento.id,))
            total = cursor.fetchone()[0]
        conn.commit()

    tipo = "Entrada" if movimiento.cantidad > 0 else "Salida/Venta"
    return {
        "status": f"{tipo} registrada",
        "producto": descripcion,
        "nuevo_stock": nuevo_stock,
        "almacen": nombre_almacen,
        "existencia_total": total,
    }


@app.get("/productos")
def listar_productos():
    with psycopg2.connect(DB_URL) as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cursor:
            # Cada producto trae "existencias": su lista de almacenes con
            # ubicación y existencia en cada uno.
            cursor.execute("""
                SELECT p.*,
                       COALESCE(
                           json_agg(
                               json_build_object(
                                   'id_almacen', a.id,
                                   'almacen', a.nombre,
                                   'ubicacion', e.ubicacion,
                                   'existencia', e.existencia
                               ) ORDER BY a.id
                           ) FILTER (WHERE e.codigo IS NOT NULL),
                           '[]'::json
                       ) AS existencias
                FROM productos p
                LEFT JOIN existencias e ON e.codigo = p.codigo
                LEFT JOIN almacenes a ON a.id = e.id_almacen
                GROUP BY p.codigo
                ORDER BY p.codigo
            """)
            return list(cursor.fetchall())


@app.put("/productos/{codigo}", dependencies=[Depends(requiere_password)])
def editar_producto(codigo: str, datos: dict = {}):
    # Limpia números (si viene "" o "-", lo convierte en el valor por defecto)
    def limpiar_numero(valor, defecto=0.0):
        if valor is None or str(valor).strip() in ("", "-", "null", "undefined"):
            return defecto
        try:
            return float(valor)
        except Exception:
            return defecto

    familia = str(datos.get("familia") or "").strip()
    marca = str(datos.get("marca") or "").strip()
    descripcion = str(datos.get("descripcion") or "").strip()
    estatus = str(datos.get("estatus") or "").strip()
    unidad = str(datos.get("unidad") or "").strip()
    ultimo_costo = limpiar_numero(datos.get("ultimo_costo"), 0.0)
    moneda = str(datos.get("moneda") or "").strip()
    precio_mayoreo = limpiar_numero(datos.get("precio_mayoreo"), 0.0)
    precio_publico = limpiar_numero(datos.get("precio_publico"), 0.0)
    existencias = datos.get("existencias")

    if not descripcion:
        raise HTTPException(status_code=400, detail="La descripción es obligatoria")

    with psycopg2.connect(DB_URL) as conn:
        with conn.cursor() as cursor:
            # La existencia y la ubicación ya no se editan aquí: van por almacén (abajo).
            cursor.execute("""
                UPDATE productos SET
                    familia = %s, marca = %s, descripcion = %s, estatus = %s,
                    unidad = %s, ultimo_costo = %s, moneda = %s, precio_mayoreo = %s,
                    precio_publico = %s, ultima_actualizacion = NOW()
                WHERE codigo = %s
            """, (familia, marca, descripcion, estatus,
                  unidad, ultimo_costo, moneda, precio_mayoreo,
                  precio_publico, codigo))
            if cursor.rowcount == 0:
                raise HTTPException(status_code=404, detail="Producto no encontrado")

            if isinstance(existencias, list):
                for e in existencias:
                    if not isinstance(e, dict):
                        raise HTTPException(status_code=400, detail="Formato de existencias inválido")
                    try:
                        id_alm = int(e.get("id_almacen"))
                    except Exception:
                        raise HTTPException(status_code=400, detail="Almacén inválido")
                    cantidad = int(limpiar_numero(e.get("existencia"), 0))
                    if cantidad < 0:
                        raise HTTPException(status_code=400, detail="La existencia no puede ser negativa")
                    ubicacion = str(e.get("ubicacion") or "").strip()

                    cursor.execute("SELECT 1 FROM almacenes WHERE id = %s", (id_alm,))
                    if not cursor.fetchone():
                        raise HTTPException(status_code=400, detail=f"El almacén {id_alm} no existe")

                    cursor.execute("""
                        INSERT INTO existencias (codigo, id_almacen, existencia, ubicacion)
                        VALUES (%s, %s, %s, %s)
                        ON CONFLICT (codigo, id_almacen)
                        DO UPDATE SET existencia = EXCLUDED.existencia, ubicacion = EXCLUDED.ubicacion
                    """, (codigo, id_alm, cantidad, ubicacion))
                recalcular_total(cursor, codigo)
        conn.commit()

    return {"status": "Producto actualizado correctamente"}


@app.delete("/productos/{codigo}", dependencies=[Depends(requiere_password)])
def eliminar_producto(codigo: str):
    with psycopg2.connect(DB_URL) as conn:
        with conn.cursor() as cursor:
            # Sus existencias por almacén se borran solas (ON DELETE CASCADE)
            cursor.execute("DELETE FROM productos WHERE codigo = %s", (codigo,))
            conn.commit()

            if cursor.rowcount == 0:
                raise HTTPException(status_code=404, detail="Producto no encontrado")

    ruta_qr = f"qrs/{codigo}.png"
    if os.path.exists(ruta_qr):
        os.remove(ruta_qr)

    return {"status": f"Producto {codigo} eliminado correctamente"}