# Changes from the original

This is a modified copy of [gwas2vcf](https://github.com/MRCIEU/gwas2vcf) **release 1.4.3** (MIT licence, see
`License`). It was edited for the HERMES 3 DCM pipeline and then for GWASHub. The first edits are not marked in the
code; GWASHub's are marked `GWASHub added` or `GWASHub changed`. To see every edit, compare the files with the
original's `1.4.3` tag.

How alleles are compared with the reference genome, switched and left-aligned is unchanged.

**Extra values carried through to the VCF**

- `PV`: the P value as uploaded (the original writes only -log10 P).
- `C37`, `P37`: chromosome and position on GRCh37, kept so that moves during the liftover can be checked.
- `NCO`: the number of controls (GWASHub).
- `IMP`: an imputation flag. GWASHub does not use it.
- Total sample size can be read from its own column (`n_col`). Without one it is cases + controls, as in the original.

**Dropped variants**

- `--rejected FILE` lists the line number of each dropped variant and the reason (GWASHub).
- A variant left with an empty allele after normalisation is skipped, with a warning.
- Harmonised variants are counted after normalisation. The original counted them before, so a variant that then failed
  was in both the harmonised and the discarded totals (GWASHub).

**Other**

- The dbSNP lookup accepts only a record at exactly the variant's position. GWASHub does not use this lookup:
  `harmonise_liftover.py` adds rsIDs with BCFtools.
- More progress messages in the log.

Only `gwas.py`, `main.py`, `param.py` and `vcf.py` differ. `pvalue_handler.py`, the alias files, `README.md` and
`License` are the original's. Its tests, documentation and Docker files are not included.
