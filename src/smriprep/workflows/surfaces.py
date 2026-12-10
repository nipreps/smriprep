# emacs: -*- mode: python; py-indent-offset: 4; indent-tabs-mode: nil -*-
# vi: set ft=python sts=4 ts=4 sw=4 et:
#
# Copyright The NiPreps Developers <nipreps@gmail.com>
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#
# We support and encourage derived works from this project, please read
# about our expectations at
#
#     https://www.nipreps.org/community/licensing/
#
"""
Surface preprocessing workflows.

**sMRIPrep** uses FreeSurfer to reconstruct surfaces from T1w/T2w
structural images.

"""

import typing as ty
import warnings

from nipype.interfaces import freesurfer as fs
from nipype.interfaces import io as nio
from nipype.interfaces import utility as niu
from nipype.interfaces.base import Undefined
from nipype.pipeline import engine as pe
from niworkflows.engine import Workflow, tag
from niworkflows.interfaces.freesurfer import (
    FSDetectInputs,
    FSInjectBrainExtracted,
    RefineBrainMask,
)
from niworkflows.interfaces.freesurfer import PatchedRobustRegister as RobustRegister
from niworkflows.interfaces.nitransforms import ConcatenateXFMs
from niworkflows.interfaces.patches import FreeSurferSource
from niworkflows.interfaces.utility import KeySelect
from niworkflows.interfaces.workbench import (
    MetricDilate,
    MetricFillHoles,
    MetricMask,
    MetricRemoveIslands,
    MetricResample,
)

import smriprep
from smriprep.interfaces.surf import MakeRibbon
from smriprep.interfaces.workbench import SurfaceResample

from ..interfaces.freesurfer import MakeMidthickness, MRIsConvertData, ReconAll, ValidateSubjectDir
from ..interfaces.gifti import MetricMath
from ..interfaces.workbench import CreateSignedDistanceVolume


@tag('anat.recon')
def init_surface_recon_wf(
    *,
    omp_nthreads: int,
    hires: bool,
    fs_no_resume: bool,
    precomputed: dict,
    name='surface_recon_wf',
):
    r"""
    Reconstruct anatomical surfaces using FreeSurfer's ``recon-all``.

    Reconstruction is performed in three phases.
    The first phase initializes the subject with T1w and T2w (if available)
    structural images and performs basic reconstruction (``autorecon1``) with the
    exception of skull-stripping.
    For example, a subject with only one session with T1w and T2w images
    would be processed by the following command::

        $ recon-all -sd <output dir>/freesurfer -subjid sub-<subject_label> \
            -i <bids-root>/sub-<subject_label>/anat/sub-<subject_label>_T1w.nii.gz \
            -T2 <bids-root>/sub-<subject_label>/anat/sub-<subject_label>_T2w.nii.gz \
            -autorecon1 \
            -noskullstrip -noT2pial -noFLAIRpial

    The second phase imports an externally computed skull-stripping mask.
    This workflow refines the external brainmask using the internal mask
    implicit the the FreeSurfer's ``aseg.mgz`` segmentation,
    to reconcile ANTs' and FreeSurfer's brain masks.

    First, the ``aseg.mgz`` mask from FreeSurfer is refined in two
    steps, using binary morphological operations:

      1. With a binary closing operation the sulci are included
         into the mask. This results in a smoother brain mask
         that does not exclude deep, wide sulci.

      2. Fill any holes (typically, there could be a hole next to
         the pineal gland and the corpora quadrigemina if the great
         cerebral brain is segmented out).

    Second, the brain mask is grown, including pixels that have a high likelihood
    to the GM tissue distribution:

      3. Dilate and subtract the brain mask, defining the region to search for candidate
         pixels that likely belong to cortical GM.

      4. Pixels found in the search region that are labeled as GM by ANTs
         (during ``antsBrainExtraction.sh``) are directly added to the new mask.

      5. Otherwise, estimate GM tissue parameters locally in  patches of ``ww`` size,
         and test the likelihood of the pixel to belong in the GM distribution.

    This procedure is inspired on mindboggle's solution to the problem:
    https://github.com/nipy/mindboggle/blob/7f91faaa7664d820fe12ccc52ebaf21d679795e2/mindboggle/guts/segment.py#L1660

    The final phase resumes reconstruction, using the T2w image to assist
    in finding the pial surface, if available.
    See :py:func:`~smriprep.workflows.surfaces.init_autorecon_resume_wf` for details.

    Memory annotations for FreeSurfer are based off `their documentation
    <https://surfer.nmr.mgh.harvard.edu/fswiki/SystemRequirements>`_.
    They specify an allocation of 4GB per subject. Here we define 5GB
    to have a certain margin.

    Workflow Graph
        .. workflow::
            :graph2use: orig
            :simple_form: yes

            from smriprep.workflows.surfaces import init_surface_recon_wf
            wf = init_surface_recon_wf(
                omp_nthreads=1,
                hires=True,
                fs_no_resume=False,
                precomputed={})

    Parameters
    ----------
    omp_nthreads : int
        Maximum number of threads an individual process may use
    hires : bool
        Enable sub-millimeter preprocessing in FreeSurfer
    fs_no_resume : bool
        use precomputed freesurfer without attempting to resume
        (eg. for longitudinal base or fastsurfer)

    Inputs
    ------
    t1w
        List of T1-weighted structural images
    t2w
        List of T2-weighted structural images (only first used)
    flair
        List of FLAIR images
    skullstripped_t1
        Skull-stripped T1-weighted image (or mask of image)
    subjects_dir
        FreeSurfer SUBJECTS_DIR
    subject_id
        FreeSurfer subject ID
    lesion_mask
        Lesion mask in T1w space (optional)

    Outputs
    -------
    subjects_dir
        FreeSurfer SUBJECTS_DIR
    subject_id
        FreeSurfer subject ID
    fsnative2t1w_xfm
        LTA-style affine matrix translating from FreeSurfer-conformed subject space to T1w

    See also
    --------
    * :py:func:`~smriprep.workflows.surfaces.init_autorecon_resume_wf`

    """
    workflow = Workflow(name=name)
    workflow.__desc__ = """\
Brain surfaces were reconstructed using `recon-all` [FreeSurfer {fs_ver},
RRID:SCR_001847, @fs_reconall], and the brain mask estimated
previously was refined with a custom variation of the method to reconcile
ANTs-derived and FreeSurfer-derived segmentations of the cortical
gray-matter of Mindboggle [RRID:SCR_002438, @mindboggle].
""".format(fs_ver=fs.Info().looseversion() or '<ver>')

    inputnode = pe.Node(
        niu.IdentityInterface(
            fields=[
                't1w',
                't2w',
                'flair',
                'skullstripped_t1',
                'subjects_dir',
                'subject_id',
                'lesion_mask',
            ]
        ),
        name='inputnode',
    )
    outputnode = pe.Node(
        niu.IdentityInterface(
            fields=[
                'subjects_dir',
                'subject_id',
                't1w2fsnative_xfm',
                'fsnative2t1w_xfm',
            ]
        ),
        name='outputnode',
    )

    recon_config = pe.Node(FSDetectInputs(hires_enabled=hires), name='recon_config')

    fov_check = pe.Node(niu.Function(function=_check_cw256), name='fov_check')
    fov_check.inputs.default_flags = ['-noskullstrip', '-noT2pial', '-noFLAIRpial']

    autorecon1 = pe.Node(
        ReconAll(directive='autorecon1', openmp=omp_nthreads),
        name='autorecon1',
        n_procs=omp_nthreads,
        mem_gb=5,
    )
    autorecon1.interface._can_resume = False
    autorecon1.interface._always_run = True

    skull_strip_extern = pe.Node(FSInjectBrainExtracted(), name='skull_strip_extern')

    autorecon_resume_wf = init_autorecon_resume_wf(omp_nthreads=omp_nthreads)

    get_surfaces = pe.Node(FreeSurferSource(), name='get_surfaces')

    midthickness = pe.MapNode(
        MakeMidthickness(thickness=True, distance=0.5, out_name='midthickness'),
        iterfield='in_file',
        name='midthickness',
        n_procs=min(omp_nthreads, 12),
    )

    save_midthickness = pe.Node(nio.DataSink(parameterization=False), name='save_midthickness')

    sync = pe.Node(
        niu.Function(
            function=_extract_fs_fields,
            output_names=['subjects_dir', 'subject_id'],
        ),
        name='sync',
    )

    if not fs_no_resume:
        workflow.connect([
            # Configuration
            (inputnode, recon_config, [('t1w', 't1w_list'),
                                       ('t2w', 't2w_list'),
                                       ('flair', 'flair_list')]),
            # Passing subjects_dir / subject_id enforces serial order
            (inputnode, autorecon1, [('subjects_dir', 'subjects_dir'),
                                     ('subject_id', 'subject_id')]),
            (autorecon1, skull_strip_extern, [('subjects_dir', 'subjects_dir'),
                                              ('subject_id', 'subject_id')]),
            (skull_strip_extern, autorecon_resume_wf, [('subjects_dir', 'inputnode.subjects_dir'),
                                                       ('subject_id', 'inputnode.subject_id')]),
            # Reconstruction phases
            (inputnode, autorecon1, [('t1w', 'T1_files')]),
            (inputnode, fov_check, [('t1w', 'in_files')]),
            (fov_check, autorecon1, [('out', 'flags')]),
            (recon_config, autorecon1, [('t2w', 'T2_file'),
                                        ('flair', 'FLAIR_file'),
                                        ('hires', 'hires'),
                                        # First run only (recon-all saves expert options)
                                        ('mris_inflate', 'mris_inflate')]),
            (inputnode, skull_strip_extern, [('skullstripped_t1', 'in_brain')]),
            (recon_config, autorecon_resume_wf, [('use_t2w', 'inputnode.use_T2'),
                                                 ('use_flair', 'inputnode.use_FLAIR')]),
            (inputnode, autorecon_resume_wf, [('lesion_mask', 'inputnode.lesion_mask')]),
            # Generate mid-thickness surfaces
            (autorecon_resume_wf, get_surfaces, [
                ('outputnode.subjects_dir', 'subjects_dir'),
                ('outputnode.subject_id', 'subject_id'),
            ]),
            (autorecon_resume_wf, save_midthickness, [
                ('outputnode.subjects_dir', 'base_directory'),
                ('outputnode.subject_id', 'container'),
            ]),
        ])  # fmt:skip
    else:
        # Check that the subject directory exists
        validate_subject_dir = pe.Node(ValidateSubjectDir(), name='validate_subject_dir')

        # Hook up get_surfaces immediately,
        # pretend to be the autorecon1 node so fsnative2t1w_xfm gets run ASAP
        autorecon1 = get_surfaces

        workflow.connect([
            (inputnode, validate_subject_dir, [
                ('subjects_dir', 'subjects_dir'),
                ('subject_id', 'subject_id'),
            ]),
            (validate_subject_dir, get_surfaces, [
                ('subjects_dir', 'subjects_dir'),
                ('subject_id', 'subject_id'),
            ]),
            (validate_subject_dir, save_midthickness, [
                ('subjects_dir', 'base_directory'),
                ('subject_id', 'container'),
            ]),
        ])  # fmt:skip

    workflow.connect([
        (get_surfaces, midthickness, [
            ('white', 'in_file'),
            ('graymid', 'graymid'),
        ]),
        (midthickness, save_midthickness, [('out_file', 'surf.@graymid')]),
        # Output
        (save_midthickness, sync, [('out_file', 'filenames')]),
        (sync, outputnode, [('subjects_dir', 'subjects_dir'),
                            ('subject_id', 'subject_id')]),
    ])  # fmt:skip

    if 'fsnative' not in precomputed.get('transforms', {}):
        fsnative2t1w_xfm = pe.Node(
            RobustRegister(auto_sens=True, est_int_scale=True), name='fsnative2t1w_xfm'
        )

        workflow.connect([
            (inputnode, fsnative2t1w_xfm, [('t1w', 'target_file')]),
            (autorecon1, fsnative2t1w_xfm, [('T1', 'source_file')]),
            (fsnative2t1w_xfm, outputnode, [('out_reg_file', 'fsnative2t1w_xfm')]),
        ])  # fmt:skip

    return workflow


@tag('anat.mask-refine')
def init_refinement_wf(
    *, image_type: ty.Literal['T1w', 'T2w'] = 'T1w', name: str = 'refinement_wf'
) -> Workflow:
    r"""
    Refine ANTs brain extraction with FreeSurfer segmentation

    Workflow Graph
        .. workflow::
            :graph2use: orig
            :simple_form: yes

            from smriprep.workflows.surfaces import init_refinement_wf
            wf = init_refinement_wf()

    Inputs
    ------
    subjects_dir
        FreeSurfer SUBJECTS_DIR
    subject_id
        FreeSurfer subject ID
    fsnative2anat_xfm
        LTA-style affine matrix translating from FreeSurfer-conformed subject space to anatomical
    reference_image
        Input
    ants_segs
        Brain tissue segmentation from ANTS ``antsBrainExtraction.sh``
    subjects_dir
        FreeSurfer SUBJECTS_DIR
    subject_id
        FreeSurfer subject ID

    Outputs
    -------
    out_brainmask
        Refined brainmask, derived from FreeSurfer's ``aseg`` volume

    See also
    --------
    * :py:func:`~smriprep.workflows.surfaces.init_autorecon_resume_wf`

    """
    workflow = Workflow(name=name)
    workflow.__desc__ = """\
Brain surfaces were reconstructed using `recon-all` [FreeSurfer {fs_ver},
RRID:SCR_001847, @fs_reconall], and the brain mask estimated
previously was refined with a custom variation of the method to reconcile
ANTs-derived and FreeSurfer-derived segmentations of the cortical
gray-matter of Mindboggle [RRID:SCR_002438, @mindboggle].
""".format(fs_ver=fs.Info().looseversion() or '<ver>')

    inputnode = pe.Node(
        niu.IdentityInterface(
            fields=[
                'reference_image',
                'ants_segs',
                'fsnative2anat_xfm',
                'subjects_dir',
                'subject_id',
            ]
        ),
        name='inputnode',
    )
    outputnode = pe.Node(
        niu.IdentityInterface(
            fields=[
                'out_brainmask',
            ]
        ),
        name='outputnode',
    )

    aseg_to_native_wf = init_segs_to_native_wf(image_type=image_type)
    refine = pe.Node(RefineBrainMask(), name='refine')

    workflow.connect([
        # Refine ANTs mask, deriving new mask from FS' aseg
        (inputnode, aseg_to_native_wf, [
            ('subjects_dir', 'inputnode.subjects_dir'),
            ('subject_id', 'inputnode.subject_id'),
            ('reference_image', 'inputnode.in_file'),
            ('fsnative2anat_xfm', 'inputnode.fsnative2anat_xfm'),
        ]),
        (inputnode, refine, [('reference_image', 'in_anat'),
                             ('ants_segs', 'in_ants')]),
        (aseg_to_native_wf, refine, [('outputnode.out_file', 'in_aseg')]),
        (refine, outputnode, [('out_file', 'out_brainmask')]),
    ])  # fmt:skip

    return workflow


@tag('anat.fs-autorecon-resume')
def init_autorecon_resume_wf(*, omp_nthreads, name='autorecon_resume_wf'):
    r"""
    Resume recon-all execution, assuming the `-autorecon1` stage has been completed.

    In order to utilize resources efficiently, this is broken down into seven
    sub-stages; after the first stage, the second and third stages may be run
    simultaneously, and the fifth and sixth stages may be run simultaneously,
    if resources permit; the fourth stage must be run prior to the fifth and
    sixth, and the seventh must be run after::

        $ recon-all -sd <output dir>/freesurfer -subjid sub-<subject_label> \
            -gcareg -canorm -careg -calabel
        $ recon-all -sd <output dir>/freesurfer -subjid sub-<subject_label> \
            -normalization2 -maskbfs -segmentation -fill
        $ recon-all -sd <output dir>/freesurfer -subjid sub-<subject_label> \
            -autorecon-hemi lh -T2pial \
            -noparcstats -noparcstats2 -noparcstats3 -nohyporelabel -nobalabels
        $ recon-all -sd <output dir>/freesurfer -subjid sub-<subject_label> \
            -autorecon-hemi rh -T2pial \
            -noparcstats -noparcstats2 -noparcstats3 -nohyporelabel -nobalabels
        $ recon-all -sd <output dir>/freesurfer -subjid sub-<subject_label> \
            -cortribbon
        $ recon-all -sd <output dir>/freesurfer -subjid sub-<subject_label> \
            -autorecon-hemi lh -nohyporelabel
        $ recon-all -sd <output dir>/freesurfer -subjid sub-<subject_label> \
            -autorecon-hemi rh -nohyporelabel
        $ recon-all -sd <output dir>/freesurfer -subjid sub-<subject_label> \
            -autorecon3

    The parcellation statistics steps are excluded from the second and third
    stages, because they require calculation of the cortical ribbon volume
    (the fourth stage).
    Hypointensity relabeling is excluded from hemisphere-specific steps to avoid
    race conditions, as it is a volumetric operation.
    A provided lesion mask is labeled as lesion before white matter segmentation
    and is excluded from the cortex.

    Workflow Graph
        .. workflow::
            :graph2use: orig
            :simple_form: yes

            from smriprep.workflows.surfaces import init_autorecon_resume_wf
            wf = init_autorecon_resume_wf(omp_nthreads=1)

    Inputs
    ------
    subjects_dir
        FreeSurfer SUBJECTS_DIR
    subject_id
        FreeSurfer subject ID
    use_T2
        Refine pial surface using T2w image
    use_FLAIR
        Refine pial surface using FLAIR image
    lesion_mask
        Lesion mask in T1w space (optional)

    Outputs
    -------
    subjects_dir
        FreeSurfer SUBJECTS_DIR
    subject_id
        FreeSurfer subject ID

    """
    workflow = Workflow(name=name)

    inputnode = pe.Node(
        niu.IdentityInterface(
            fields=['subjects_dir', 'subject_id', 'use_T2', 'use_FLAIR', 'lesion_mask']
        ),
        name='inputnode',
    )

    outputnode = pe.Node(
        niu.IdentityInterface(fields=['subjects_dir', 'subject_id']), name='outputnode'
    )

    # FreeSurfer 7.3 removed gcareg from autorecon2-volonly
    # Adding it directly in would force it to run every time
    gcareg = pe.Node(
        ReconAll(directive=Undefined, steps=['gcareg'], openmp=omp_nthreads),
        n_procs=omp_nthreads,
        mem_gb=5,
        name='gcareg',
    )
    gcareg.interface._always_run = True

    # Run the autorecon2-volonly steps individually so a provided lesion mask
    # is labeled before the white matter fill
    autorecon2_label = pe.Node(
        ReconAll(
            directive=Undefined,
            steps=['canorm', 'careg', 'calabel'],
            openmp=omp_nthreads,
        ),
        n_procs=omp_nthreads,
        mem_gb=5,
        name='autorecon2_label',
    )
    autorecon2_label.interface._always_run = True

    mark_lesion = pe.Node(
        niu.Function(
            function=_mark_lesion,
            output_names=['subjects_dir', 'subject_id', 'surf_flags'],
        ),
        name='mark_lesion',
    )
    mark_lesion.inputs.surf_flags = [
        '-noparcstats',
        '-noparcstats2',
        '-noparcstats3',
        '-nohyporelabel',
        '-nobalabels',
    ]

    autorecon2_vol = pe.Node(
        ReconAll(
            directive=Undefined,
            steps=['normalization2', 'maskbfs', 'segmentation', 'fill'],
            openmp=omp_nthreads,
        ),
        n_procs=omp_nthreads,
        mem_gb=5,
        name='autorecon2_vol',
    )
    autorecon2_vol.interface._always_run = True

    autorecon_surfs = pe.MapNode(
        ReconAll(directive='autorecon-hemi', openmp=omp_nthreads),
        iterfield='hemi',
        n_procs=omp_nthreads,
        mem_gb=5,
        name='autorecon_surfs',
    )
    autorecon_surfs.inputs.hemi = ['lh', 'rh']
    autorecon_surfs.interface._always_run = True

    # -cortribbon is a prerequisite for -parcstats, -parcstats2, -parcstats3
    # Claiming two threads because pial refinement can be split by hemisphere
    # if -T2pial or -FLAIRpial is enabled.
    # Parallelizing by hemisphere saves ~30 minutes over simply enabling
    # OpenMP on an 8 core machine.
    cortribbon = pe.Node(
        ReconAll(directive=Undefined, steps=['cortribbon'], parallel=True),
        n_procs=2,
        name='cortribbon',
    )
    cortribbon.interface._always_run = True

    # -parcstats* can be run per-hemisphere
    # -hyporelabel is volumetric, even though it's part of -autorecon-hemi
    parcstats = pe.MapNode(
        ReconAll(directive='autorecon-hemi', flags=['-nohyporelabel'], openmp=omp_nthreads),
        iterfield='hemi',
        n_procs=omp_nthreads,
        mem_gb=5,
        name='parcstats',
    )
    parcstats.inputs.hemi = ['lh', 'rh']
    parcstats.interface._always_run = True

    # Runs: -hyporelabel -aparc2aseg -apas2aseg -segstats -wmparc
    # All volumetric, so don't
    autorecon3 = pe.Node(
        ReconAll(directive='autorecon3', openmp=omp_nthreads),
        n_procs=omp_nthreads,
        mem_gb=5,
        name='autorecon3',
    )
    autorecon3.interface._always_run = True

    def _dedup(in_list):
        vals = set(in_list)
        if len(vals) > 1:
            raise ValueError(f"Non-identical values can't be deduplicated:\n{in_list!r}")
        return vals.pop()

    workflow.connect([
        (inputnode, cortribbon, [('use_T2', 'use_T2'),
                                 ('use_FLAIR', 'use_FLAIR')]),
        (inputnode, gcareg, [('subjects_dir', 'subjects_dir'),
                             ('subject_id', 'subject_id')]),
        (gcareg, autorecon2_label, [('subjects_dir', 'subjects_dir'),
                                    ('subject_id', 'subject_id')]),
        (autorecon2_label, mark_lesion, [('subjects_dir', 'subjects_dir'),
                                         ('subject_id', 'subject_id')]),
        (inputnode, mark_lesion, [('lesion_mask', 'in_files')]),
        (mark_lesion, autorecon2_vol, [('subjects_dir', 'subjects_dir'),
                                       ('subject_id', 'subject_id')]),
        (autorecon2_vol, autorecon_surfs, [('subjects_dir', 'subjects_dir'),
                                           ('subject_id', 'subject_id')]),
        (mark_lesion, autorecon_surfs, [('surf_flags', 'flags')]),
        (autorecon_surfs, cortribbon, [(('subjects_dir', _dedup), 'subjects_dir'),
                                       (('subject_id', _dedup), 'subject_id')]),
        (cortribbon, parcstats, [('subjects_dir', 'subjects_dir'),
                                 ('subject_id', 'subject_id')]),
        (parcstats, autorecon3, [(('subjects_dir', _dedup), 'subjects_dir'),
                                 (('subject_id', _dedup), 'subject_id')]),
        (autorecon3, outputnode, [('subjects_dir', 'subjects_dir'),
                                  ('subject_id', 'subject_id')]),
    ])  # fmt:skip

    return workflow


@tag('anat.surface-derivatives')
def init_surface_derivatives_wf(
    *,
    image_type: ty.Literal['T1w', 'T2w'] = 'T1w',
    name: str = 'surface_derivatives_wf',
):
    r"""
    Generate sMRIPrep derivatives from FreeSurfer derivatives

    Workflow Graph
        .. workflow::
            :graph2use: orig
            :simple_form: yes

            from smriprep.workflows.surfaces import init_surface_derivatives_wf
            wf = init_surface_derivatives_wf()

    Inputs
    ------
    reference
        Reference image in native anatomical space, for defining a resampling grid
    fsnative2anat_xfm
        LTA-style affine matrix translating from FreeSurfer-conformed subject space to anatomical
    subjects_dir
        FreeSurfer SUBJECTS_DIR
    subject_id
        FreeSurfer subject ID

    Outputs
    -------
    surfaces
        GIFTI surfaces for gray/white matter boundary, pial surface,
        midthickness (or graymid) surface, and inflated surfaces
    morphometrics
        GIFTIs of cortical thickness, curvature, and sulcal depth
    out_aseg
        FreeSurfer's aseg segmentation, in native anatomical space
    out_aparc
        FreeSurfer's aparc+aseg segmentation, in native anatomical space

    See also
    --------
    * :py:func:`~smriprep.workflows.surfaces.init_gifti_surface_wf`

    """
    workflow = Workflow(name=name)

    inputnode = pe.Node(
        niu.IdentityInterface(
            fields=[
                'subjects_dir',
                'subject_id',
                'fsnative2anat_xfm',
                'reference',
            ]
        ),
        name='inputnode',
    )
    outputnode = pe.Node(
        niu.IdentityInterface(
            fields=[
                'inflated',
                'curv',
                'out_aseg',
                'out_aparc',
            ]
        ),
        name='outputnode',
    )

    gifti_surfaces_wf = init_gifti_surfaces_wf(surfaces=['inflated'])
    gifti_morph_wf = init_gifti_morphometrics_wf(morphometrics=['curv'])
    aseg_to_native_wf = init_segs_to_native_wf(image_type=image_type)
    aparc_to_native_wf = init_segs_to_native_wf(image_type=image_type, segmentation='aparc_aseg')

    # fmt:off
    workflow.connect([
        # Configuration
        (inputnode, gifti_surfaces_wf, [
            ('subjects_dir', 'inputnode.subjects_dir'),
            ('subject_id', 'inputnode.subject_id'),
            ('fsnative2anat_xfm', 'inputnode.fsnative2anat_xfm'),
        ]),
        (inputnode, gifti_morph_wf, [
            ('subjects_dir', 'inputnode.subjects_dir'),
            ('subject_id', 'inputnode.subject_id'),
        ]),
        (inputnode, aseg_to_native_wf, [
            ('subjects_dir', 'inputnode.subjects_dir'),
            ('subject_id', 'inputnode.subject_id'),
            ('reference', 'inputnode.in_file'),
            ('fsnative2anat_xfm', 'inputnode.fsnative2anat_xfm'),
        ]),
        (inputnode, aparc_to_native_wf, [
            ('subjects_dir', 'inputnode.subjects_dir'),
            ('subject_id', 'inputnode.subject_id'),
            ('reference', 'inputnode.in_file'),
            ('fsnative2anat_xfm', 'inputnode.fsnative2anat_xfm'),
        ]),

        # Output
        (gifti_surfaces_wf, outputnode, [('outputnode.inflated', 'inflated')]),
        (aseg_to_native_wf, outputnode, [('outputnode.out_file', 'out_aseg')]),
        (aparc_to_native_wf, outputnode, [('outputnode.out_file', 'out_aparc')]),
        (gifti_morph_wf, outputnode, [('outputnode.curv', 'curv')]),
    ])
    # fmt:on

    return workflow


@tag('anat.fslr-reg')
def init_fsLR_reg_wf(*, name='fsLR_reg_wf'):
    """Generate GIFTI registration files to fsLR space"""
    from ..interfaces.workbench import SurfaceSphereProjectUnproject

    workflow = Workflow(name=name)

    inputnode = pe.Node(niu.IdentityInterface(['sphere_reg', 'sulc']), name='inputnode')
    outputnode = pe.Node(niu.IdentityInterface(['sphere_reg_fsLR']), name='outputnode')

    # Via
    # ${CARET7DIR}/wb_command -surface-sphere-project-unproject
    #   "$NativeFolder"/"$Subject"."$Hemisphere".sphere.reg.native.surf.gii
    #   fsaverage/"$Subject"."$Hemisphere".sphere."$HighResMesh"k_fs_"$Hemisphere".surf.gii
    #   fsaverage/"$Subject"."$Hemisphere".def_sphere."$HighResMesh"k_fs_"$Hemisphere".surf.gii
    #   "$NativeFolder"/"$Subject"."$Hemisphere".sphere.reg.reg_LR.native.surf.gii
    project_unproject = pe.MapNode(
        SurfaceSphereProjectUnproject(),
        iterfield=['sphere_in', 'sphere_project_to', 'sphere_unproject_from'],
        name='project_unproject',
    )
    atlases = smriprep.load_data('atlases')
    project_unproject.inputs.sphere_project_to = [
        atlases / 'fs_L' / 'fsaverage.L.sphere.164k_fs_L.surf.gii',
        atlases / 'fs_R' / 'fsaverage.R.sphere.164k_fs_R.surf.gii',
    ]
    project_unproject.inputs.sphere_unproject_from = [
        atlases / 'fs_L' / 'fs_L-to-fs_LR_fsaverage.L_LR.spherical_std.164k_fs_L.surf.gii',
        atlases / 'fs_R' / 'fs_R-to-fs_LR_fsaverage.R_LR.spherical_std.164k_fs_R.surf.gii',
    ]

    # fmt:off
    workflow.connect([
        (inputnode, project_unproject, [('sphere_reg', 'sphere_in')]),
        (project_unproject, outputnode, [('sphere_out', 'sphere_reg_fsLR')]),
    ])
    # fmt:on

    return workflow


@tag('anat.msm-sulc')
def init_msm_sulc_wf(*, sloppy: bool = False, name: str = 'msm_sulc_wf'):
    """Run MSMSulc registration to fsLR surfaces, per hemisphere."""
    from ..interfaces.msm import MSM
    from ..interfaces.workbench import (
        SurfaceAffineRegression,
        SurfaceApplyAffine,
        SurfaceModifySphere,
    )

    workflow = Workflow(name=name)
    inputnode = pe.Node(
        niu.IdentityInterface(fields=['sulc', 'sphere', 'sphere_reg_fsLR']),
        name='inputnode',
    )
    outputnode = pe.Node(niu.IdentityInterface(fields=['sphere_reg_fsLR']), name='outputnode')

    # 0) Calculate affine
    # ${CARET7DIR}/wb_command -surface-affine-regression \
    # $SUB.L.sphere.native.surf.gii  \
    # $SUB.sphere.reg.reg_LR.native.surf.gii \
    # "$AtlasSpaceFolder"/"$NativeFolder"/MSMSulc/${Hemisphere}.mat
    regress_affine = pe.MapNode(
        SurfaceAffineRegression(),
        iterfield=['in_surface', 'target_surface'],
        name='regress_affine',
    )

    # 1) Apply affine to native sphere:
    # wb_command -surface-apply-affine \
    # ${SUB}.L.sphere.native.surf.gii \
    # L.mat \
    # ${SUB}.L.sphere_rot.native.surf.gii
    apply_surface_affine = pe.MapNode(
        SurfaceApplyAffine(),
        iterfield=['in_surface', 'in_affine'],
        name='apply_surface_affine',
    )

    # Fix for oblongated sphere
    modify_sphere = pe.MapNode(
        SurfaceModifySphere(radius=100),
        iterfield=['in_surface'],
        name='modify_sphere',
    )

    # 2) Invert sulc
    # wb_command -metric-math "-1 * var" ...
    invert_sulc = pe.MapNode(
        MetricMath(metric='sulc', operation='invert'),
        iterfield=['metric_file', 'hemisphere'],
        name='invert_sulc',
    )
    invert_sulc.inputs.hemisphere = ['L', 'R']

    # 3) Run MSMSulc
    # ./msm_centos_v3 --conf=MSMSulcStrainFinalconf \
    # --inmesh=${SUB}.${HEMI}.sphere_rot.native.surf.gii
    # --refmesh=fsaverage.${HEMI}_LR.spherical_std.164k_fs_LR.surf.gii
    # --indata=sub-${SUB}_ses-${SES}_hemi-${HEMI)_sulc.shape.gii \
    # --refdata=tpl-fsaverage_hemi-${HEMI}_den-164k_sulc.shape.gii \
    # --out=${HEMI}. --verbose
    atlases = smriprep.load_data('atlases')
    msm_conf = smriprep.load_data(f'msm/MSMSulcStrain{"Sloppy" if sloppy else "Final"}conf')
    msmsulc = pe.MapNode(
        MSM(verbose=True, config_file=msm_conf),
        iterfield=['in_mesh', 'reference_mesh', 'in_data', 'reference_data', 'out_base'],
        name='msmsulc',
        mem_gb=2,
    )
    msmsulc.inputs.out_base = ['lh.', 'rh.']  # To placate Path2BIDS
    msmsulc.inputs.reference_mesh = [
        str(atlases / f'fsaverage.{hemi}_LR.spherical_std.164k_fs_LR.surf.gii') for hemi in 'LR'
    ]
    msmsulc.inputs.reference_data = [
        str(atlases / f'{hemi}.refsulc.164k_fs_LR.shape.gii') for hemi in 'LR'
    ]
    workflow.connect([
        (inputnode, regress_affine, [
            ('sphere', 'in_surface'),
            ('sphere_reg_fsLR', 'target_surface'),
        ]),
        (inputnode, apply_surface_affine, [('sphere', 'in_surface')]),
        (inputnode, invert_sulc, [('sulc', 'metric_file')]),
        (regress_affine, apply_surface_affine, [('out_affine', 'in_affine')]),
        (apply_surface_affine, modify_sphere, [('out_surface', 'in_surface')]),
        (modify_sphere, msmsulc, [('out_surface', 'in_mesh')]),
        (invert_sulc, msmsulc, [('metric_file', 'in_data')]),
        (msmsulc, outputnode, [('warped_mesh', 'sphere_reg_fsLR')]),
    ])  # fmt:skip
    return workflow


def init_gifti_surfaces_wf(
    *,
    surfaces: list[str] = ('pial', 'midthickness', 'inflated', 'white'),
    to_scanner: bool = True,
    name: str = 'gifti_surface_wf',
):
    r"""
    Prepare GIFTI surfaces from a FreeSurfer subjects directory.

    The default surfaces are ``lh/rh.pial``, ``lh/rh.midthickness``,
    ``lh/rh.inflated``, and ``lh/rh.white``.

    Vertex coordinates are :py:class:`transformed
    <smriprep.interfaces.NormalizeSurf>` to align with native anatomical space
    when ``fsnative2anat_xfm`` is provided.

    Workflow Graph
        .. workflow::
            :graph2use: orig
            :simple_form: yes

            from smriprep.workflows.surfaces import init_gifti_surfaces_wf
            wf = init_gifti_surfaces_wf()

    Inputs
    ------
    subjects_dir
        FreeSurfer SUBJECTS_DIR
    subject_id
        FreeSurfer subject ID
    fsnative2anat_xfm
        LTA formatted affine transform file

    Outputs
    -------
    surfaces
        GIFTI surfaces for all requested surfaces
    ``<surface>``
        Left and right GIFTIs for each surface passed to ``surfaces``

    """
    from ..interfaces.surf import NormalizeSurf

    workflow = Workflow(name=name)

    inputnode = pe.Node(
        niu.IdentityInterface(['subjects_dir', 'subject_id', 'fsnative2anat_xfm']),
        name='inputnode',
    )
    outputnode = pe.Node(niu.IdentityInterface(['surfaces', *surfaces]), name='outputnode')

    get_surfaces = pe.Node(
        niu.Function(function=_get_surfaces, output_names=surfaces),
        name='get_surfaces',
    )
    get_surfaces.inputs.surfaces = surfaces

    surface_list = pe.Node(
        niu.Merge(len(surfaces), ravel_inputs=True),
        name='surface_list',
        run_without_submitting=True,
    )
    fs2gii = pe.MapNode(
        fs.MRIsConvert(out_datatype='gii', to_scanner=to_scanner),
        iterfield='in_file',
        name='fs2gii',
    )
    fix_surfs = pe.MapNode(NormalizeSurf(), iterfield='in_file', name='fix_surfs')

    surface_groups = pe.Node(
        niu.Split(splits=[2] * len(surfaces)),
        name='surface_groups',
        run_without_submitting=True,
    )

    workflow.connect([
        (inputnode, get_surfaces, [
            ('subjects_dir', 'subjects_dir'),
            ('subject_id', 'subject_id'),
        ]),
        (inputnode, fix_surfs, [
            ('fsnative2anat_xfm', 'transform_file'),
        ]),
        (get_surfaces, surface_list, [
            (surf, f'in{i}') for i, surf in enumerate(surfaces, start=1)
        ]),
        (surface_list, fs2gii, [('out', 'in_file')]),
        (fs2gii, fix_surfs, [('converted', 'in_file')]),
        (fix_surfs, outputnode, [('out_file', 'surfaces')]),
        (fix_surfs, surface_groups, [('out_file', 'inlist')]),
        (surface_groups, outputnode, [
            (f'out{i}', surf) for i, surf in enumerate(surfaces, start=1)
        ]),
    ])  # fmt:skip
    return workflow


def init_gifti_morphometrics_wf(
    *,
    morphometrics: list[str] = ('thickness', 'curv', 'sulc'),
    name: str = 'gifti_morphometrics_wf',
):
    r"""
    Prepare GIFTI shape files from morphometrics found in a FreeSurfer subjects
    directory.

    The default morphometrics are ``lh/rh.thickness``, ``lh/rh.curv``, and
    ``lh/rh.sulc``.

    Workflow Graph
        .. workflow::
            :graph2use: orig
            :simple_form: yes

            from smriprep.workflows.surfaces import init_gifti_morphometrics_wf
            wf = init_gifti_morphometrics_wf()

    Inputs
    ------
    subjects_dir
        FreeSurfer SUBJECTS_DIR
    subject_id
        FreeSurfer subject ID

    Outputs
    -------
    morphometrics
        GIFTI shape files for all requested morphometrics
    ``<morphometric>``
        Left and right GIFTIs for each morphometry type passed to ``morphometrics``

    """
    workflow = Workflow(name=name)

    inputnode = pe.Node(
        niu.IdentityInterface(['subjects_dir', 'subject_id']),
        name='inputnode',
    )
    outputnode = pe.Node(
        niu.IdentityInterface(
            [
                'morphometrics',
                *morphometrics,
            ]
        ),
        name='outputnode',
    )

    get_subject = pe.Node(FreeSurferSource(), name='get_surfaces')

    morphometry_list = pe.Node(
        niu.Merge(len(morphometrics), ravel_inputs=True),
        name='surfmorph_list',
        run_without_submitting=True,
    )
    morphs2gii = pe.MapNode(
        MRIsConvertData(out_datatype='gii'),
        iterfield='scalarcurv_file',
        name='morphs2gii',
    )

    morph_groups = pe.Node(
        niu.Split(splits=[2] * len(morphometrics)),
        name='morph_groups',
        run_without_submitting=True,
    )

    # fmt:off
    workflow.connect([
        (inputnode, get_subject, [('subjects_dir', 'subjects_dir'),
                                  ('subject_id', 'subject_id')]),
        (get_subject, morphometry_list, [
            ((morph, _sorted_by_basename), f'in{i}')
            for i, morph in enumerate(morphometrics, start=1)
        ]),
        (morphometry_list, morphs2gii, [('out', 'scalarcurv_file')]),
        (morphs2gii, outputnode, [('converted', 'morphometrics')]),
        # Output individual surfaces as well
        (morphs2gii, morph_groups, [('converted', 'inlist')]),
        (morph_groups, outputnode, [
            (f'out{i}', surf) for i, surf in enumerate(morphometrics, start=1)
        ]),
    ])
    # fmt:on
    return workflow


@tag('anat.hcp-morphs')
def init_hcp_morphometrics_wf(
    *,
    omp_nthreads: int,
    name: str = 'hcp_morphometrics_wf',
) -> Workflow:
    """Convert FreeSurfer-style morphometrics to HCP-style.

    The HCP uses different conventions for curvature and sulcal depth from FreeSurfer,
    and performs some geometric preprocessing steps to get final metrics and a
    subject-specific cortical ROI.

    Workflow Graph

    .. workflow::

        from smriprep.workflows.surfaces import init_hcp_morphometrics_wf
        wf = init_hcp_morphometrics_wf(omp_nthreads=1)

    Parameters
    ----------
    omp_nthreads
        Maximum number of threads an individual process may use

    Inputs
    ------
    subject_id
        FreeSurfer subject ID
    thickness
        FreeSurfer thickness file in GIFTI format
    curv
        FreeSurfer curvature file in GIFTI format
    sulc
        FreeSurfer sulcal depth file in GIFTI format

    Outputs
    -------
    thickness
        HCP-style thickness file in GIFTI format
    curv
        HCP-style curvature file in GIFTI format
    sulc
        HCP-style sulcal depth file in GIFTI format
    """
    DEFAULT_MEMORY_MIN_GB = 0.01

    workflow = Workflow(name=name)

    inputnode = pe.Node(
        niu.IdentityInterface(fields=['subject_id', 'thickness', 'curv', 'sulc', 'midthickness']),
        name='inputnode',
    )

    itersource = pe.Node(
        niu.IdentityInterface(fields=['hemi']),
        name='itersource',
        iterables=[('hemi', ['L', 'R'])],
    )

    outputnode = pe.JoinNode(
        niu.IdentityInterface(fields=['thickness', 'curv', 'sulc']),
        name='outputnode',
        joinsource='itersource',
    )

    select_surfaces = pe.Node(
        KeySelect(
            fields=[
                'thickness',
                'curv',
                'sulc',
                'midthickness',
            ],
            keys=['L', 'R'],
        ),
        name='select_surfaces',
        run_without_submitting=True,
    )

    # HCP inverts curvature and sulcal depth relative to FreeSurfer
    invert_curv = pe.Node(MetricMath(metric='curv', operation='invert'), name='invert_curv')
    invert_sulc = pe.Node(MetricMath(metric='sulc', operation='invert'), name='invert_sulc')
    # Thickness is presumably already positive, but HCP uses abs(-thickness)
    abs_thickness = pe.Node(MetricMath(metric='thickness', operation='abs'), name='abs_thickness')

    # Dilation happens separately from ROI creation
    dilate_curv = pe.Node(
        MetricDilate(distance=10, nearest=True),
        name='dilate_curv',
        n_procs=omp_nthreads,
        mem_gb=DEFAULT_MEMORY_MIN_GB,
    )
    dilate_thickness = pe.Node(
        MetricDilate(distance=10, nearest=True),
        name='dilate_thickness',
        n_procs=omp_nthreads,
        mem_gb=DEFAULT_MEMORY_MIN_GB,
    )

    workflow.connect([
        (inputnode, select_surfaces, [
            ('thickness', 'thickness'),
            ('curv', 'curv'),
            ('sulc', 'sulc'),
            ('midthickness', 'midthickness'),
        ]),
        (inputnode, invert_curv, [('subject_id', 'subject_id')]),
        (inputnode, invert_sulc, [('subject_id', 'subject_id')]),
        (inputnode, abs_thickness, [('subject_id', 'subject_id')]),
        (itersource, select_surfaces, [('hemi', 'key')]),
        (itersource, invert_curv, [('hemi', 'hemisphere')]),
        (itersource, invert_sulc, [('hemi', 'hemisphere')]),
        (itersource, abs_thickness, [('hemi', 'hemisphere')]),
        (select_surfaces, invert_curv, [('curv', 'metric_file')]),
        (select_surfaces, invert_sulc, [('sulc', 'metric_file')]),
        (select_surfaces, abs_thickness, [('thickness', 'metric_file')]),
        (select_surfaces, dilate_curv, [('midthickness', 'surf_file')]),
        (select_surfaces, dilate_thickness, [('midthickness', 'surf_file')]),
        (invert_curv, dilate_curv, [('metric_file', 'in_file')]),
        (abs_thickness, dilate_thickness, [('metric_file', 'in_file')]),
        (dilate_curv, outputnode, [('out_file', 'curv')]),
        (dilate_thickness, outputnode, [('out_file', 'thickness')]),
        (invert_sulc, outputnode, [('metric_file', 'sulc')]),
    ])  # fmt:skip

    return workflow


def init_cortex_masks_wf(
    *,
    name: str = 'cortex_masks_wf',
):
    """Create cortical surface masks from surface files.

    Workflow Graph
        .. workflow::
            :graph2use: orig
            :simple_form: yes

            from smriprep.workflows.surfaces import init_cortex_masks_wf
            wf = init_cortex_masks_wf()

    Inputs
    ------
    midthickness : len-2 list of str
        Each hemisphere's FreeSurfer midthickness surface file in GIFTI format
    thickness : len-2 list of str
        Each hemisphere's FreeSurfer thickness file in GIFTI format

    Outputs
    -------
    cortex_masks : len-2 list of str
        Cortical surface mask in GIFTI format for each hemisphere
    source_files : len-2 list of lists of str
        Each hemisphere's source files, which are used to create the mask
    """
    DEFAULT_MEMORY_MIN_GB = 0.01

    workflow = Workflow(name=name)

    inputnode = pe.Node(
        niu.IdentityInterface(fields=['midthickness', 'thickness']),
        name='inputnode',
    )

    itersource = pe.Node(
        niu.IdentityInterface(fields=['hemi']),
        name='itersource',
        iterables=[('hemi', ['L', 'R'])],
    )

    outputnode = pe.JoinNode(
        niu.IdentityInterface(fields=['cortex_masks', 'source_files']),
        name='outputnode',
        joinsource='itersource',
    )

    select_surfaces = pe.Node(
        KeySelect(fields=['thickness', 'midthickness'], keys=['L', 'R']),
        name='select_surfaces',
        run_without_submitting=True,
    )

    combine_sources = pe.Node(niu.Merge(2), name='combine_sources', run_without_submitting=True)

    abs_thickness = pe.Node(
        MetricMath(metric='thickness', operation='abs'),
        name='abs_thickness',
        mem_gb=DEFAULT_MEMORY_MIN_GB,
    )
    initial_roi = pe.Node(
        MetricMath(metric='roi', operation='bin'), name='initial_roi', mem_gb=DEFAULT_MEMORY_MIN_GB
    )
    fill_holes = pe.Node(MetricFillHoles(), name='fill_holes', mem_gb=DEFAULT_MEMORY_MIN_GB)
    native_roi = pe.Node(MetricRemoveIslands(), name='native_roi', mem_gb=DEFAULT_MEMORY_MIN_GB)

    workflow.connect([
        (inputnode, select_surfaces, [
            ('thickness', 'thickness'),
            ('midthickness', 'midthickness'),
        ]),
        (itersource, select_surfaces, [('hemi', 'key')]),
        (itersource, abs_thickness, [('hemi', 'hemisphere')]),
        (itersource, initial_roi, [('hemi', 'hemisphere')]),
        (select_surfaces, abs_thickness, [('thickness', 'metric_file')]),
        (select_surfaces, fill_holes, [('midthickness', 'surface_file')]),
        (select_surfaces, native_roi, [('midthickness', 'surface_file')]),
        (abs_thickness, initial_roi, [('metric_file', 'metric_file')]),
        (initial_roi, fill_holes, [('metric_file', 'metric_file')]),
        (fill_holes, native_roi, [('out_file', 'metric_file')]),
        (native_roi, outputnode, [('out_file', 'cortex_masks')]),
        (select_surfaces, combine_sources, [
            ('midthickness', 'in1'),
            ('thickness', 'in2'),
        ]),
        (combine_sources, outputnode, [('out', 'source_files')]),
    ])  # fmt:skip

    return workflow


@tag('anat.segs-to-anat')
def init_segs_to_native_wf(
    *,
    image_type: ty.Literal['T1w', 'T2w'] = 'T1w',
    segmentation: ty.Literal['aseg', 'aparc_aseg', 'aparc_a2009s', 'aparc_dkt'] | str = 'aseg',
    name: str = 'segs_to_native_wf',
) -> Workflow:
    """
    Get a segmentation from FreeSurfer conformed space into native anatomical space.

    Workflow Graph
        .. workflow::
            :graph2use: orig
            :simple_form: yes

            from smriprep.workflows.surfaces import init_segs_to_native_wf
            wf = init_segs_to_native_wf()

    Parameters
    ----------
    image_type
        MR anatomical image type ('T1w' or 'T2w')
    segmentation
        The name of a segmentation ('aseg' or 'aparc_aseg' or 'wmparc')

    Inputs
    ------
    in_file
        Anatomical, merged anatomical image after INU correction
    subjects_dir
        FreeSurfer SUBJECTS_DIR
    subject_id
        FreeSurfer subject ID
    fsnative2anat_xfm
        LTA-style affine matrix translating from FreeSurfer-conformed subject space to anatomical

    Outputs
    -------
    out_file
        The selected segmentation, after resampling in native space

    """
    workflow = Workflow(name=f'{name}_{segmentation}')
    inputnode = pe.Node(
        niu.IdentityInterface(['in_file', 'subjects_dir', 'subject_id', 'fsnative2anat_xfm']),
        name='inputnode',
    )
    outputnode = pe.Node(niu.IdentityInterface(['out_file']), name='outputnode')
    # Extract the aseg and aparc+aseg outputs
    fssource = pe.Node(FreeSurferSource(), name='fs_datasource')

    lta = pe.Node(ConcatenateXFMs(out_fmt='fs'), name='lta', run_without_submitting=True)

    # Resample from Freesurfer anat to native anat, applying any offset in fsnative2anat_xfm,
    # and convert to NIfTI while we're at it
    resample = pe.Node(
        fs.ApplyVolTransform(transformed_file='seg.nii.gz', interp='nearest'),
        name='resample',
    )

    select_seg = pe.Node(niu.Function(function=_select_seg), name='select_seg')
    select_seg.inputs.segmentation = segmentation

    anat = 'T2' if image_type == 'T2w' else 'T1'

    workflow.connect([
        (inputnode, fssource, [
            ('subjects_dir', 'subjects_dir'),
            ('subject_id', 'subject_id')]),
        (inputnode, lta, [('in_file', 'reference'),
                          ('fsnative2anat_xfm', 'in_xfms')]),
        (fssource, lta, [(anat, 'moving')]),
        (inputnode, resample, [('in_file', 'target_file')]),
        (fssource, select_seg, [(segmentation, 'in_files')]),
        (select_seg, resample, [('out', 'source_file')]),
        (lta, resample, [('out_xfm', 'lta_file')]),
        (resample, outputnode, [('transformed_file', 'out_file')]),
    ])  # fmt:skip
    return workflow


@tag('anat.ribbon-mask')
def init_anat_ribbon_wf(name='anat_ribbon_wf'):
    """Create anatomical ribbon mask

    Workflow Graph

        .. workflow::
            :graph2use: orig
            :simple_form: yes

            from smriprep.workflows.surfaces import init_anat_ribbon_wf
            wf = init_anat_ribbon_wf()

    Inputs
    ------
    white
        Left and right gray/white surfaces (as GIFTI files)
    pial
        Left and right pial surfaces (as GIFTI files)
    ref_file
        Reference image (one 3D volume) to define the target space

    Outputs
    -------
    anat_ribbon
        Cortical gray matter mask, sampled into ``ref_file`` space
    """
    DEFAULT_MEMORY_MIN_GB = 0.01
    workflow = pe.Workflow(name=name)

    inputnode = pe.Node(
        niu.IdentityInterface(fields=['white', 'pial', 'ref_file']),
        name='inputnode',
    )
    outputnode = pe.Node(niu.IdentityInterface(fields=['anat_ribbon']), name='outputnode')

    create_wm_distvol = pe.MapNode(
        CreateSignedDistanceVolume(),
        iterfield=['surf_file'],
        name='create_wm_distvol',
    )

    create_pial_distvol = pe.MapNode(
        CreateSignedDistanceVolume(),
        iterfield=['surf_file'],
        name='create_pial_distvol',
    )

    make_ribbon = pe.Node(MakeRibbon(), name='make_ribbon', mem_gb=DEFAULT_MEMORY_MIN_GB)

    workflow.connect([
        (inputnode, create_wm_distvol, [
            ('white', 'surf_file'),
            ('ref_file', 'ref_file'),
        ]),
        (inputnode, create_pial_distvol, [
            ('pial', 'surf_file'),
            ('ref_file', 'ref_file'),
        ]),
        (create_wm_distvol, make_ribbon, [('out_file', 'white_distvols')]),
        (create_pial_distvol, make_ribbon, [('out_file', 'pial_distvols')]),
        (make_ribbon, outputnode, [('ribbon', 'anat_ribbon')]),
    ])  # fmt:skip
    return workflow


def init_resample_surfaces_wf(
    surfaces: list[str],
    template: str = 'fsLR',
    cohort: str | None = None,
    space: str | None = 'fsLR',
    density: str | None = None,
    grayord_density: str | None = None,
    name: str = 'resample_surfaces_wf',
):
    """
    Resample subject surfaces surface to specified template space and density,
    using a given registration space.

    Workflow Graph
        .. workflow::
            :graph2use: colored
            :simple_form: yes

            from smriprep.workflows.surfaces import init_resample_surfaces_wf
            wf = init_resample_surfaces_wf(
                surfaces=['white', 'pial', 'midthickness'],
                template='onavg',
                density='10k',
            )

    Parameters
    ----------
    surfaces : :class:`list` of :class:`str`
        Names of surfaces (e.g., ``'white'``) to resample. Both hemispheres will be resampled.
    template : :class:`str`
        The template space to resample to, e.g., ``'onavg'``, ``'fsLR'``.
    cohort : :class:`str` or :obj:`None`
        The template cohort to use, if the template provides multiple.
    space : :class:`str` or :obj:`None`
        The registration space for which there are both subject and template
        registration spheres.
        If ``None``, the template space is used.
    density : :class:`str`
        The density to resample to, e.g., ``'10k'``, ``'41k'``. Number of vertices per hemisphere.
    name : :class:`str`
        Unique name for the subworkflow (default: ``"resample_surfaces_wf"``)

    Inputs
    ------
    ``<surface>``
        Left and right GIFTIs for each surface name passed to ``surfaces``.
    ``sphere_reg_<space>``
        GIFTI surface mesh corresponding to the subject's registration sphere to ``space``.

    Outputs
    -------
    ``<surface>_<template>``
        Left and right GIFTI surface mesh corresponding to the input surface, resampled to the
        specified space and density.
    """
    import templateflow.api as tf
    from niworkflows.engine.workflows import LiterateWorkflow as Workflow

    if density is None:
        if grayord_density is None:
            raise ValueError('No density specified. Set density argument.')
        density = '32k' if grayord_density == '91k' else '59k'
        warnings.warn(
            'Deprecated grayord_density passed. Replace with\n\t'
            "density='32k' if grayord_density == '91k' else '59k'",
            DeprecationWarning,
            stacklevel=2,
        )

    workflow = Workflow(name=name)

    inputnode = pe.Node(
        niu.IdentityInterface(fields=[*surfaces, f'sphere_reg_{space}']),
        name='inputnode',
    )

    outputnode = pe.Node(
        niu.IdentityInterface(fields=[f'{surf}_{template}' for surf in surfaces]),
        name='outputnode',
    )

    surface_list = pe.Node(
        niu.Merge(len(surfaces), ravel_inputs=True),
        name='surface_list',
        run_without_submitting=True,
    )

    resampler = pe.MapNode(
        SurfaceResample(method='BARYCENTRIC'),
        iterfield=['surface_in', 'current_sphere', 'new_sphere'],
        name='resampler',
    )
    resampler.inputs.new_sphere = [
        str(
            tf.get(
                template=template,
                cohort=cohort,
                space=space if space != template else None,
                hemi=hemi,
                density=density,
                suffix='sphere',
                extension='.surf.gii',
            )
        )
        # Order matters. Iterate over surfaces, then hemis to get L R L R L R
        for _surf in surfaces
        for hemi in ['L', 'R']
    ]

    surface_groups = pe.Node(
        niu.Split(splits=[2] * len(surfaces)),
        name='surface_groups',
        run_without_submitting=True,
    )

    workflow.connect([
        (inputnode, surface_list, [
            ((surf, _sorted_by_basename), f'in{i}')
            for i, surf in enumerate(surfaces, start=1)
        ]),
        (inputnode, resampler, [
            ((f'sphere_reg_{space}', _repeat, len(surfaces)), 'current_sphere'),
        ]),
        (surface_list, resampler, [('out', 'surface_in')]),
        (resampler, surface_groups, [('surface_out', 'inlist')]),
        (surface_groups, outputnode, [
            (f'out{i}', f'{surf}_{template}') for i, surf in enumerate(surfaces, start=1)
        ]),
    ])  # fmt:skip

    return workflow


@tag('anat.resample-morphs-grayords')
def init_morph_grayords_wf(
    grayord_density: ty.Literal['91k', '170k'],
    omp_nthreads: int,
    name: str = 'morph_grayords_wf',
):
    """
    Sample Grayordinates files onto the fsLR atlas.

    Outputs are in CIFTI2 format.

    Workflow Graph
        .. workflow::
            :graph2use: colored
            :simple_form: yes

            from smriprep.workflows.surfaces import init_morph_grayords_wf
            wf = init_morph_grayords_wf(grayord_density="91k", omp_nthreads=1)

    Parameters
    ----------
    grayord_density : :obj:`str`
        Either `91k` or `170k`, representing the total of vertices or *grayordinates*.
    name : :obj:`str`
        Unique name for the subworkflow (default: ``"morph_grayords_wf"``)

    Inputs
    ------
    curv
        HCP-style curvature file in GIFTI format
    sulc
        HCP-style sulcal depth file in GIFTI format
    thickness
        HCP-style thickness file in GIFTI format
    roi
        HCP-style cortical ROI file in GIFTI format
    midthickness
        GIFTI surface mesh corresponding to the midthickness surface
    sphere_reg_fsLR
        GIFTI surface mesh corresponding to the subject's fsLR registration sphere

    Outputs
    -------
    curv_fsLR
        HCP-style curvature file in CIFTI-2 format, resampled to fsLR
    curv_metadata
        Path to JSON file containing metadata corresponding to ``curv_fsLR``
    sulc_fsLR
        HCP-style sulcal depth file in CIFTI-2 format, resampled to fsLR
    sulc_metadata
        Path to JSON file containing metadata corresponding to ``sulc_fsLR``
    thickness_fsLR
        HCP-style thickness file in CIFTI-2 format, resampled to fsLR
    """
    import templateflow.api as tf
    from niworkflows.engine.workflows import LiterateWorkflow as Workflow

    from smriprep.interfaces.cifti import GenerateDScalar

    workflow = Workflow(name=name)
    workflow.__desc__ = f"""\
*Grayordinate* "dscalar" files containing {grayord_density} samples were
resampled onto fsLR using the Connectome Workbench [@hcppipelines].
"""

    fslr_density = '32k' if grayord_density == '91k' else '59k'

    inputnode = pe.Node(
        niu.IdentityInterface(
            fields=[
                'curv',
                'sulc',
                'thickness',
                'roi',
                'midthickness',
                'midthickness_fsLR',
                'sphere_reg_fsLR',
            ]
        ),
        name='inputnode',
    )

    # Note we have to use a different name than itersource to
    # avoid duplicates in the workflow graph, even though the
    # previous was already Joined
    hemisource = pe.Node(
        niu.IdentityInterface(fields=['hemi']),
        name='hemisource',
        iterables=[('hemi', ['L', 'R'])],
    )

    outputnode = pe.Node(
        niu.IdentityInterface(
            fields=[
                'curv_fsLR',
                'curv_metadata',
                'sulc_fsLR',
                'sulc_metadata',
                'thickness_fsLR',
                'thickness_metadata',
            ]
        ),
        name='outputnode',
    )

    atlases = smriprep.load_data('atlases')
    select_surfaces = pe.Node(
        KeySelect(
            fields=[
                'curv',
                'sulc',
                'thickness',
                'roi',
                'midthickness',
                'midthickness_fsLR',
                'sphere_reg_fsLR',
                'template_sphere',
                'template_roi',
            ],
            keys=['L', 'R'],
        ),
        name='select_surfaces',
        run_without_submitting=True,
    )
    select_surfaces.inputs.template_sphere = [
        str(
            tf.get(
                template='fsLR',
                density=fslr_density,
                suffix='sphere',
                hemi=hemi,
                space=None,
                extension='.surf.gii',
            )
        )
        for hemi in ['L', 'R']
    ]
    select_surfaces.inputs.template_roi = [
        str(atlases / f'L.atlasroi.{fslr_density}_fs_LR.shape.gii'),
        str(atlases / f'R.atlasroi.{fslr_density}_fs_LR.shape.gii'),
    ]

    workflow.connect([
        (inputnode, select_surfaces, [
            ('curv', 'curv'),
            ('sulc', 'sulc'),
            ('thickness', 'thickness'),
            ('roi', 'roi'),
            ('midthickness', 'midthickness'),
            ('midthickness_fsLR', 'midthickness_fsLR'),
            ('sphere_reg_fsLR', 'sphere_reg_fsLR'),
        ]),
        (hemisource, select_surfaces, [('hemi', 'key')]),
    ])  # fmt:skip

    for metric in ('curv', 'sulc', 'thickness'):
        resampler = pe.Node(
            MetricResample(method='ADAP_BARY_AREA', area_surfs=True),
            name=f'resample_{metric}',
            n_procs=omp_nthreads,
        )
        mask_fsLR = pe.Node(
            MetricMask(),
            name=f'mask_{metric}',
            n_procs=omp_nthreads,
        )
        cifti_metric = pe.JoinNode(
            GenerateDScalar(grayordinates=grayord_density, scalar_name=metric),
            name=f'cifti_{metric}',
            joinfield=['scalar_surfs'],
            joinsource='hemisource',
        )

        workflow.connect([
            (select_surfaces, resampler, [
                (metric, 'in_file'),
                ('sphere_reg_fsLR', 'current_sphere'),
                ('template_sphere', 'new_sphere'),
                ('midthickness', 'current_area'),
                ('midthickness_fsLR', 'new_area'),
                ('roi', 'roi_metric'),
            ]),
            (select_surfaces, mask_fsLR, [('template_roi', 'mask')]),
            (resampler, mask_fsLR, [('out_file', 'in_file')]),
            (mask_fsLR, cifti_metric, [('out_file', 'scalar_surfs')]),
            (cifti_metric, outputnode, [
                ('out_file', f'{metric}_fsLR'),
                ('out_metadata', f'{metric}_metadata'),
            ]),
        ])  # fmt:skip

    return workflow


def _check_cw256(in_files, default_flags):
    import numpy as np
    from nibabel.funcs import concat_images

    if isinstance(in_files, str):
        in_files = [in_files]
    summary_img = concat_images(in_files)
    fov = np.array(summary_img.shape[:3]) * summary_img.header.get_zooms()[:3]
    flags = list(default_flags)
    if np.any(fov > 256):
        flags.append('-cw256')
    return flags


def _mark_lesion(
    subjects_dir: str,
    subject_id: str,
    surf_flags: list[str],
    in_files: str | list[str] | None = None,
) -> tuple[str, str, list[str]]:
    """Write a lesion mask into ``aseg.presurf.mgz``.

    Lesion voxels inside the brain are labeled ``Left-Lesion`` or ``Right-Lesion``
    depending on the closest hemisphere.

    Parameters
    ----------
    subjects_dir
        FreeSurfer SUBJECTS_DIR
    subject_id
        FreeSurfer subject ID
    surf_flags
        Flags for the hemisphere steps
    in_files
        Lesion mask in T1w space (optional)

    Returns
    -------
    tuple
        subjects_dir
            FreeSurfer SUBJECTS_DIR
        subject_id
            FreeSurfer subject ID
        surf_flags
            Flags for the hemisphere steps (with ``-rip-lesion`` if lesion present)
    """
    from pathlib import Path

    import nibabel as nb
    import numpy as np
    from nibabel.processing import resample_from_to
    from scipy.ndimage import distance_transform_edt

    if not in_files:  # Undefined or None or empty
        return subjects_dir, subject_id, list(surf_flags)
    if isinstance(in_files, str):
        in_files = [in_files]

    mri = Path(subjects_dir) / subject_id / 'mri'
    segimg = nb.load(mri / 'aseg.presurf.mgz')
    segm = np.asarray(segimg.dataobj).astype(np.int32)
    lesion = np.zeros(segm.shape, dtype=bool)
    for in_file in in_files:
        img = nb.load(in_file)
        img = nb.Nifti1Image((np.asarray(img.dataobj) > 0).astype(np.uint8), img.affine)
        lesion |= np.asarray(resample_from_to(img, segimg, order=0).dataobj) > 0
    lesion &= np.asarray(nb.load(mri / 'brainmask.mgz').dataobj) > 0
    if not lesion.any():
        return subjects_dir, subject_id, list(surf_flags)

    # FreeSurferColorLUT left and right hemisphere labels
    left_hemi = np.isin(segm, [2, 3, 4, 5, 7, 8, 10, 11, 12, 13, 17, 18, 26, 28, 30, 31])
    right_hemi = np.isin(segm, [41, 42, 43, 44, 46, 47, 49, 50, 51, 52, 53, 54, 58, 60, 62, 63])
    dist_to_left = distance_transform_edt(~left_hemi)
    dist_to_right = distance_transform_edt(~right_hemi)
    segm[lesion & (dist_to_left <= dist_to_right)] = 25
    segm[lesion & (dist_to_left > dist_to_right)] = 57
    nb.MGHImage(segm, segimg.affine, segimg.header).to_filename(mri / 'aseg.presurf.mgz')
    return subjects_dir, subject_id, list(surf_flags) + ['-rip-lesion']


def _sorted_by_basename(inlist):
    from os.path import basename

    return sorted(inlist, key=lambda x: str(basename(x)))


def _extract_fs_fields(filenames: str | list[str]) -> tuple[str, str]:
    from pathlib import Path

    if isinstance(filenames, str):
        filenames = [filenames]
    paths = [Path(fn) for fn in filenames]
    sub_dir = paths[0].parent.parent
    subjects_dir, subject_id = sub_dir.parent, sub_dir.name
    if not all(path.parent.parent == sub_dir for path in paths):
        raise ValueError(f'Expected surface files from one subject.\nReceived: {filenames}')
    return str(subjects_dir), subject_id


def _get_surfaces(subjects_dir: str, subject_id: str, surfaces: list[str]) -> tuple[list[str]]:
    """
    Get a list of FreeSurfer surface files for a given subject.

    If ``midthickness`` is requested but not present in the directory,
    ``graymid`` will be returned instead. For surfaces with dots (``.``) in
    their names, pass the name with underscores (``_``).

    Parameters
    ----------
    subjects_dir
        FreeSurfer SUBJECTS_DIR
    subject_id
        FreeSurfer subject ID
    surfaces
        List of surfaces to fetch

    Returns
    -------
    tuple
        A list of surfaces for each requested surface, sorted

    """
    from pathlib import Path

    expanded_surfaces = surfaces.copy()
    if 'midthickness' in surfaces:
        expanded_surfaces.append('graymid')

    surf_dir = Path(subjects_dir) / subject_id / 'surf'
    all_surfs = {
        surface: sorted(str(fn) for fn in surf_dir.glob(f'[lr]h.{surface.replace("_", ".")}'))
        for surface in expanded_surfaces
    }

    if all_surfs.get('graymid') and not all_surfs.get('midthickness'):
        all_surfs['midthickness'] = all_surfs.pop('graymid')

    ret = tuple(all_surfs[surface] for surface in surfaces)
    return ret if len(ret) > 1 else ret[0]


def _select_seg(in_files, segmentation):
    if isinstance(in_files, str):
        return in_files

    seg_mapping = {'aparc_aseg': 'aparc+', 'aparc_a2009s': 'a2009s+', 'aparc_dkt': 'DKTatlas+'}
    if segmentation in seg_mapping:
        segmentation = seg_mapping[segmentation]

        for fl in in_files:
            if segmentation in fl:
                return fl
    raise FileNotFoundError(f'No segmentation containing "{segmentation}" was found.')


def _repeat(seq: list, count: int) -> list:
    return seq * count


def _check_subjects_dir(subjects_dir: str, subject_id: str) -> tuple[str, str]:
    """Raise an error if subject's directory does not exist.

    Parameters
    ----------
    subjects_dir
        FreeSurfer SUBJECTS_DIR
    subject_id
        FreeSurfer subject ID

    Returns
    -------
    tuple
        A tuple of the subjects_dir and subject_id
    """
    from pathlib import Path

    subjects_dir = Path(subjects_dir)
    if not subjects_dir.exists():
        raise FileNotFoundError(f'Subject directory {subjects_dir} does not exist.')
    if not (subjects_dir / subject_id).exists():
        raise FileNotFoundError(f'Subject {subject_id} does not exist in {subjects_dir}.')

    return str(subjects_dir), subject_id
