"""Suggest a column mapping from a file header: first the fields of a program whose header the synonyms would read
wrongly (_program), then the rest from case- and punctuation-insensitive synonyms."""
import re

SYNONYMS = {
    "rsid": ["rsid", "snp", "snpid", "markername", "markerid", "variantid", "id", "rs", "rsnumber", "marker", "variant"],
    "chr": ["chr", "chrom", "chromosome", "chrnum", "hg19chr", "hg38chr", "ch"],
    "pos": ["pos", "bp", "position", "basepairlocation", "genpos", "bpos", "posb37", "posb38", "location"],
    "ea": ["ea", "effectallele", "a1", "allele1", "alt", "testedallele", "riskallele", "codedallele", "effectallelea1", "acoded"],
    "oa": ["oa", "otherallele", "noneffectallele", "nea", "a2", "allele2", "allele0", "ref", "referenceallele", "noncodedallele", "anoncoded"],
    "eaf": ["eaf", "effectallelefrequency", "freq", "freq1", "frq", "a1freq", "af", "maf", "effectallelefreq", "freqa1", "afreqcoded"],
    "beta": ["beta", "effect", "b", "logor", "or", "oddsratio", "estimate", "betas"],
    "se": ["se", "standarderror", "stderr", "selogor", "logorse", "sebeta", "sterr"],
    "p": ["p", "pval", "pvalue", "pvalues", "pv", "pval1", "pwald", "plrt", "pvaluegc"],
    "log10p": ["log10p", "mlog10p", "neglog10p", "minuslog10p", "lp", "log10pval", "logp", "mlogp"],
    "n": ["n", "ntotal", "totaln", "neff", "samplesize", "nsamples", "nobs", "obsct"],
    "ncase": ["ncase", "ncases", "cases", "ncas", "nca", "numcases", "nevents"],
    "ncontrol": ["ncontrol", "ncontrols", "controls", "nctrl", "ncon", "nco", "numcontrols"],
    "info": ["info", "rsq", "r2", "imputationinfo", "infoscore", "impinfo", "imputationquality",
             "imputationqualityscore"],
}


def _norm(c: str) -> str:
    return re.sub(r"[^a-z0-9]", "", c.lower())


def _program(normed: dict) -> tuple[str | None, dict, list[dict]]:
    """A program whose allele columns the synonyms would get wrong: its name, the fields it decides ({field: column};
    None leaves the field empty, because no column in the file holds it) and notes for the contributor
    ({severity, text}). gwashub/parse warns when a file recognised here has its effect allele mapped elsewhere."""
    col = normed.get
    a1, a2, af2 = col("allele1"), col("allele2"), col("afallele2")
    if a2 and (af2 or col("acallele2")):
        # SAIGE: BETA, AF_Allele2 and AC_Allele2 refer to Allele2 (in METAL's output, Allele1 is the effect allele)
        decided = {k: v for k, v in {"ea": a2, "oa": a1, "eaf": af2}.items() if v}
        other = f" and {a1} the other allele" if a1 else ""
        return "SAIGE", decided, [{"severity": "info", "text": f"This looks like SAIGE output: its effects and allele "
                                   f"frequencies refer to {a2}, so {a2} is the effect allele{other}."}]
    ea, ref, alt = col("a1"), col("ref"), col("alt")
    if ea and ref and alt:
        # PLINK 2 --glm: effects refer to A1, by default the non-major allele, so REF in some rows and ALT in others. The
        # other allele is OMITTED (AX in versions before it; A2 in files that add one), never REF.
        other = col("omitted") or col("ax") or col("a2")
        why = f"its effects refer to {ea}, which by default is {ref} in some rows and {alt} in others"
        if other:
            return "PLINK 2", {"ea": ea, "oa": other}, [{"severity": "info", "text": f"This looks like PLINK 2 output: "
                                                         f"{why}, so the other allele is {other}, not {ref}."}]
        return "PLINK 2", {"ea": ea, "oa": None}, [{"severity": "warn", "text": (
            f"This looks like PLINK 2 output without an OMITTED column: {why}, so no column in this file holds the "
            f"other allele. Run PLINK 2 again with --glm cols=+omitted, or add a column with the allele that is not {ea}.")}]
    return None, {}, []


def suggest(columns: list[str]) -> dict:
    """Returns {"mapping": {std: column}, "effect_type": "or"|"beta", "program": a recognised program or None,
    "notes": [{severity: "info"|"warn", text}] (why its columns were chosen, shown on the upload page)}."""
    normed = {_norm(c): c for c in columns}
    program, decided, notes = _program(normed)
    mapping = {k: v for k, v in decided.items() if v}
    used = set(mapping.values())
    for std, names in SYNONYMS.items():
        if std in decided:
            continue
        for n in names:
            if n in normed and normed[n] not in used:
                mapping[std] = normed[n]
                used.add(normed[n])
                break
    effect = "or" if mapping.get("beta") and _norm(mapping["beta"]) in ("or", "oddsratio") else "beta"
    return {"mapping": {k: mapping[k] for k in SYNONYMS if k in mapping}, "effect_type": effect, "program": program,
            "notes": notes}
