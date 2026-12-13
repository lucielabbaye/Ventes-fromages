import csv
import hmac
import io
import os
import sqlite3
from datetime import date
from pathlib import Path

from flask import Flask, Response, g, redirect, render_template, request, url_for

DB_PATH = Path(os.environ.get("DB_PATH", Path(__file__).parent / "ventes.db"))
APP_PASSWORD = os.environ.get("APP_PASSWORD")
LIEUX = ["Ferme", "Marché"]
PAIEMENTS = ["Espèces", "Chèque", "Carte", "Autre"]

app = Flask(__name__)

DATABASE_URL = os.environ.get("DATABASE_URL")  # PostgreSQL (ex : Supabase) ; sinon SQLite local
PG = bool(DATABASE_URL)
if PG:
    import psycopg2
    import psycopg2.extras

    IntegrityError = psycopg2.IntegrityError
else:
    IntegrityError = sqlite3.IntegrityError

PK = "SERIAL PRIMARY KEY" if PG else "INTEGER PRIMARY KEY AUTOINCREMENT"
REAL = "DOUBLE PRECISION" if PG else "REAL"

SCHEMA = [
    f"""CREATE TABLE IF NOT EXISTS produits (
    id {PK},
    nom TEXT NOT NULL UNIQUE,
    prix {REAL} NOT NULL,
    unite TEXT NOT NULL DEFAULT 'pièce',
    actif INTEGER NOT NULL DEFAULT 1
)""",
    f"""CREATE TABLE IF NOT EXISTS ventes (
    id {PK},
    date TEXT NOT NULL,
    lieu TEXT NOT NULL,
    detail_lieu TEXT NOT NULL DEFAULT '',
    produit_id INTEGER NOT NULL REFERENCES produits(id),
    quantite {REAL} NOT NULL,
    prix_unitaire {REAL} NOT NULL,
    paiement TEXT NOT NULL
)""",
]


class Connexion:
    """Interface commune SQLite / PostgreSQL (paramètres en '?')."""

    def __init__(self):
        if PG:
            self.conn = psycopg2.connect(DATABASE_URL)
        else:
            self.conn = sqlite3.connect(DB_PATH)
            self.conn.row_factory = sqlite3.Row

    def execute(self, sql, params=()):
        if PG:
            cur = self.conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
            cur.execute(sql.replace("?", "%s"), params)
            return cur
        return self.conn.execute(sql, params)

    def commit(self):
        self.conn.commit()

    def rollback(self):
        self.conn.rollback()

    def close(self):
        self.conn.close()


@app.before_request
def exiger_mot_de_passe():
    if not APP_PASSWORD:
        return None
    auth = request.authorization
    if auth and hmac.compare_digest((auth.password or "").encode(), APP_PASSWORD.encode()):
        return None
    return Response("Mot de passe requis", 401, {"WWW-Authenticate": 'Basic realm="Ventes"'})


def db():
    if "db" not in g:
        g.db = Connexion()
    return g.db


@app.teardown_appcontext
def close_db(_):
    conn = g.pop("db", None)
    if conn:
        conn.close()


def init_db():
    conn = Connexion()
    for stmt in SCHEMA:
        conn.execute(stmt)
    conn.commit()
    conn.close()


def to_float(value):
    return float(value.replace(",", ".").strip())


@app.route("/")
def index():
    jour = request.args.get("date") or date.today().isoformat()
    produits = db().execute("SELECT * FROM produits WHERE actif=1 ORDER BY nom").fetchall()
    ventes = db().execute(
        """SELECT v.*, p.nom, p.unite, v.quantite*v.prix_unitaire AS total
           FROM ventes v JOIN produits p ON p.id=v.produit_id
           WHERE v.date=? ORDER BY v.id DESC""",
        (jour,),
    ).fetchall()
    total = sum(v["total"] for v in ventes)
    return render_template(
        "index.html", produits=produits, ventes=ventes, jour=jour, total=total,
        lieux=LIEUX, paiements=PAIEMENTS,
    )


@app.post("/ventes")
def ajouter_vente():
    f = request.form
    produit = db().execute("SELECT * FROM produits WHERE id=?", (f["produit_id"],)).fetchone()
    if produit is None:
        return "Produit inconnu", 400
    prix = to_float(f["prix"]) if f.get("prix") else produit["prix"]
    db().execute(
        """INSERT INTO ventes (date, lieu, detail_lieu, produit_id, quantite, prix_unitaire, paiement)
           VALUES (?,?,?,?,?,?,?)""",
        (f["date"], f["lieu"], f.get("detail_lieu", "").strip(), produit["id"],
         to_float(f["quantite"]), prix, f["paiement"]),
    )
    db().commit()
    return redirect(url_for("index", date=f["date"]))


@app.post("/ventes/<int:vente_id>/supprimer")
def supprimer_vente(vente_id):
    row = db().execute("SELECT date FROM ventes WHERE id=?", (vente_id,)).fetchone()
    db().execute("DELETE FROM ventes WHERE id=?", (vente_id,))
    db().commit()
    return redirect(url_for("index", date=row["date"] if row else None))


@app.route("/produits", methods=["GET", "POST"])
def produits():
    if request.method == "POST":
        f = request.form
        try:
            db().execute(
                "INSERT INTO produits (nom, prix, unite) VALUES (?,?,?)",
                (f["nom"].strip(), to_float(f["prix"]), f["unite"].strip() or "pièce"),
            )
            db().commit()
        except IntegrityError:
            db().rollback()  # nom déjà existant
        return redirect(url_for("produits"))
    liste = db().execute("SELECT * FROM produits ORDER BY actif DESC, nom").fetchall()
    return render_template("produits.html", produits=liste)


@app.post("/produits/<int:pid>/prix")
def modifier_prix(pid):
    db().execute("UPDATE produits SET prix=? WHERE id=?", (to_float(request.form["prix"]), pid))
    db().commit()
    return redirect(url_for("produits"))


@app.post("/produits/<int:pid>/actif")
def basculer_actif(pid):
    db().execute("UPDATE produits SET actif=1-actif WHERE id=?", (pid,))
    db().commit()
    return redirect(url_for("produits"))


@app.route("/bilan")
def bilan():
    debut = request.args.get("debut") or date.today().replace(day=1).isoformat()
    fin = request.args.get("fin") or date.today().isoformat()
    q = lambda sql: db().execute(sql, (debut, fin)).fetchall()
    base = "FROM ventes v JOIN produits p ON p.id=v.produit_id WHERE v.date BETWEEN ? AND ?"
    par_lieu = q(f"SELECT v.lieu, v.detail_lieu, SUM(v.quantite*v.prix_unitaire) AS total {base} GROUP BY v.lieu, v.detail_lieu ORDER BY total DESC")
    par_produit = q(f"SELECT p.nom, p.unite, SUM(v.quantite) AS qte, SUM(v.quantite*v.prix_unitaire) AS total {base} GROUP BY p.id ORDER BY total DESC")
    par_paiement = q(f"SELECT v.paiement, SUM(v.quantite*v.prix_unitaire) AS total {base} GROUP BY v.paiement ORDER BY total DESC")
    total = sum(r["total"] for r in par_lieu)
    return render_template(
        "bilan.html", debut=debut, fin=fin, total=total,
        par_lieu=par_lieu, par_produit=par_produit, par_paiement=par_paiement,
    )


@app.route("/export.csv")
def export():
    rows = db().execute(
        """SELECT v.date, v.lieu, v.detail_lieu, p.nom, v.quantite, p.unite,
                  v.prix_unitaire, v.quantite*v.prix_unitaire AS total, v.paiement
           FROM ventes v JOIN produits p ON p.id=v.produit_id ORDER BY v.date, v.id"""
    ).fetchall()
    out = io.StringIO()
    w = csv.writer(out, delimiter=";")
    w.writerow(["Date", "Lieu", "Détail lieu", "Produit", "Quantité", "Unité", "Prix unitaire", "Total", "Paiement"])
    for r in rows:
        w.writerow(list(r))
    return Response(
        "\ufeff" + out.getvalue(), mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=ventes.csv"},
    )


@app.template_filter("eur")
def eur(v):
    return f"{v or 0:,.2f} €".replace(",", " ").replace(".", ",")


init_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
