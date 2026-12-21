# Changelog

What changes for people who use or run GWASHub, newest first. A version that changes QC or meta-analysis results says so.

## Unreleased

Nothing has been released yet. The first release will contain:

- **The website:** projects with uploader and reviewer roles, an upload wizard and a bulk upload script, study metadata,
  dataset review, meta-analysis, guided tours and a practice project.
- **Quality control:** versioned pipelines. The default has eight steps: parse, filter, harmonise and lift over to GRCh38,
  allele frequency check, LD score regression, summary statistics, plots and a report.
- **Meta-analysis:** GWAMA (default) and METAL, with lead loci, locus and forest plots, and checks for overlapping datasets.
- **Consortium steps, methods and images** by pull request (`CONTRIBUTING.md`).
- **Records for repeating a run:** each one keeps its pipeline version, settings, reference file versions, image digests and
  source commit. The images' Python and R packages have fixed versions.
- **Running it:** on one computer, on AWS (`docs/AWS_FULL.md`) or on a shared host (`docs/SHARED_HOST.md`).

Known limitation: an insertion and a deletion at the same position with the same two alleles are treated as one variant
([issue 4](https://github.com/ihi-comp-med/gwashub/issues/4)).
