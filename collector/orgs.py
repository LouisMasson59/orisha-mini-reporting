"""Résolution des noms d'organisation : le filtre `organization` des API attend le NOM exact.
On le retrouve à partir du search key du magasin (config `search_key`), avec repli sur `api_name`."""
import re
from .store import CONFIG

_cache = {}


def resolve(client) -> dict:
    """{code_magasin: nom exact de l'organisation}"""
    if "stores" in _cache:
        return _cache["stores"]
    by_sk = {}
    try:
        by_sk = {str(o.get("searchKey")): o.get("name") for o in client.get("Organization")}
    except SystemExit:
        pass
    res = {st["code"]: by_sk.get(str(st.get("search_key", st["code"]))) or st.get("api_name") for st in CONFIG["stores"]}
    _cache["stores"] = res
    return res


def purchase_orgs(client) -> list:
    names = []
    for o in CONFIG["purchase_orgs"]:
        names += list(resolve(client).values()) if o == "@magasins" else [o]
    return list(dict.fromkeys(names))


def siren_de(tax_id) -> str | None:
    """SIREN (9 chiffres) déduit du n° fiscal Openbravo : SIREN, SIRET (14 chiffres) ou n° de TVA FRxx + SIREN."""
    d = re.sub(r"\D", "", str(tax_id or ""))
    if len(d) == 9:
        return d
    if len(d) == 14:
        return d[:9]
    if len(d) == 11 and str(tax_id).strip().upper().startswith("FR"):
        return d[2:]
    return None


_FISC = re.compile(r"siren|siret|tax|vat|tva|fiscal|legal|raison|social|duns|d_u_n_s", re.I)


def _feuilles(obj, chemin=""):
    """Toutes les valeurs simples d'un enregistrement (y compris onglets imbriqués) : [(chemin, clé, valeur)]."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from _feuilles(v, f"{chemin}.{k}" if chemin else str(k)) if isinstance(v, (dict, list)) else [((f"{chemin}.{k}" if chemin else str(k)), str(k), v)]
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _feuilles(v, f"{chemin}[{i}]")


def infos_fiscales(o: dict) -> dict:
    """SIREN / n° fiscal / raison sociale d'une organisation, quel que soit l'emplacement du champ dans l'export :
    champ « SIREN » ou « SIRET » (module de localisation française), sinon n° fiscal (taxID : SIREN, SIRET ou TVA FRxx+SIREN)."""
    siren = n_fiscal = raison = None
    champs = {}
    for chemin, cle, v in _feuilles(o):
        if v in (None, "", False, True) or not _FISC.search(cle):
            continue
        champs[chemin] = v
        k = cle.lower()
        if "siren" in k and not siren:
            siren = siren_de(v)
        elif "siret" in k and not siren:
            d = re.sub(r"\D", "", str(v))
            siren = d[:9] if len(d) >= 9 else None
        elif ("taxid" in k or "vat" in k or "tva" in k or "fiscal" in k) and not n_fiscal:
            n_fiscal = str(v)
        elif ("legalname" in k or "raison" in k or "socialname" in k) and not raison:
            raison = str(v)
    return {"siren": siren or siren_de(n_fiscal), "n_fiscal": n_fiscal, "raison_sociale": raison, "champs_fiscaux": champs}


def decouvrir(client, now_iso: str) -> dict:
    """Liste des organisations Openbravo pour l'onglet Administration (docs/data/ref/organisations.json).
    Un magasin = une organisation avec un entrepôt de stock (onHandWarehouses) ou un client anonyme de caisse."""
    from .store import CONFIG, save_json
    out, cles = [], set()
    orgs = client.get("Organization")
    # l'onglet « Information » (n° fiscal, SIREN…) n'est pas toujours inclus dans l'export Organization : lecture complémentaire
    compl = {}
    for ep in ("OrganizationInformation", "OrganizationInfo"):
        try:
            for r in client.get(ep):
                org = r.get("organization")
                org = (org.get("searchKey") or org.get("name") or org.get("id")) if isinstance(org, dict) else org
                if org:
                    compl.setdefault(str(org), []).append(r)
            if compl:
                break
        except SystemExit:
            continue
    for o in orgs:
        cles.update(o.keys())
        whs = sorted((w for w in o.get("onHandWarehouses") or [] if isinstance(w, dict) and w.get("active", True) is not False),
                     key=lambda w: w.get("priority") or 0)
        parent = o.get("parent") or o.get("parentOrganization")
        extra = compl.get(str(o.get("searchKey"))) or compl.get(str(o.get("name"))) or compl.get(str(o.get("id"))) or []
        fi = infos_fiscales(dict(o, _information=extra))
        out.append({"code": str(o.get("searchKey") or o.get("id")), "nom": o.get("name"),
                    "raison_sociale": fi["raison_sociale"] or (o.get("legalName") if isinstance(o.get("legalName"), str) else None),
                    "n_fiscal": fi["n_fiscal"], "siren": fi["siren"], "champs_fiscaux": fi["champs_fiscaux"],
                    "entrepots": [w.get("warehouse") for w in whs if w.get("warehouse")],
                    "parent": parent.get("name") if isinstance(parent, dict) else parent,
                    "magasin": bool(whs or o.get("anonymousCustomer") or o.get("lastTouchPointStoreOpening"))})
    # un magasin sans n° fiscal hérite de celui de son organisation mère (entité juridique : « Franchisee 1 », « France »…)
    par_nom = {o["nom"]: o for o in out}
    for o in out:
        p, vus = o, set()
        while not p.get("siren") and p.get("parent") in par_nom and p["parent"] not in vus:
            vus.add(p["parent"])
            p = par_nom[p["parent"]]
        if p is not o and p.get("siren"):
            o.update(siren=p["siren"], siren_herite_de=p["nom"], raison_sociale=o.get("raison_sociale") or p.get("raison_sociale"))
    out.sort(key=lambda x: (not x["magasin"], x["code"]))
    # configuration en vigueur (codes des historiques existants, libellés, entrepôts) : point de départ de l'écran
    actuelle = {}
    for s in CONFIG["stores"]:
        actuelle[str(s.get("search_key", s["code"]))] = {"code": s["code"], "label": s["label"], "warehouse": s["warehouse"], "type": s.get("type", "Magasin"),
                                                         "ventes": s.get("ventes", True), "stocks": s.get("stocks", True), "reappro": False}
    for m in (CONFIG.get("reappro") or {}).get("magasins", []):
        e = actuelle.setdefault(str(m.get("search_key", m["code"])), {"code": m["code"], "label": m.get("label", m["code"]), "warehouse": m["warehouse"],
                                                                       "type": "Magasin", "ventes": False, "stocks": False})
        e.update(reappro=True, prefixe_commande=m.get("prefixe_commande"))
    res = {"maj": now_iso, "source": client.source, "organisations": out, "config_actuelle": actuelle,
           "diagnostic": {"champs_export_organization": sorted(cles), "information_complementaire": bool(compl)}}
    print(f"Organisations : {len(out)}, SIREN trouvé pour {sum(1 for o in out if o.get('siren'))} ; champs de l'export : {', '.join(sorted(cles))}")
    save_json("ref/organisations.json", res)
    return res
