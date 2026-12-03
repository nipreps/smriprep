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
"""Interfaces for creating anatomical BIDS sources and FreeSurfer IDs."""

from nipype.interfaces.base import File, SimpleInterface, TraitedSpec, isdefined, traits
from nipype.interfaces.utility.base import _ravel

from ..utils.misc import stringify_sessions


class _BIDSSourceFileInputSpec(TraitedSpec):
    bids_info = traits.Dict(
        mandatory=True,
        desc='BIDS information dictionary',
    )
    precomputed = traits.Dict({}, usedefault=True, desc='Precomputed BIDS information')
    sessionwise = traits.Bool(False, usedefault=True, desc='Keep session information')
    anat_type = traits.Enum('t1w', 't2w', usedefault=True, desc='Anatomical reference type')


class _BIDSSourceFileOutputSpec(TraitedSpec):
    source_file = File(desc='Source file')


class BIDSSourceFile(SimpleInterface):
    input_spec = _BIDSSourceFileInputSpec
    output_spec = _BIDSSourceFileOutputSpec

    def _run_interface(self, runtime):
        anat_type = self.inputs.anat_type
        src = self.inputs.bids_info.get(anat_type)

        if not src:
            preprocessed = self.inputs.precomputed.get('images', {}).get(f'{anat_type}_preproc')
            if not preprocessed:
                raise ValueError(f'No {anat_type} source images or precomputed anatomical image')
            src = _ravel(self.inputs.bids_info.get('bold') or []) or preprocessed

        self._results['source_file'] = _create_multi_source_file(
            src,
            sessionwise=self.inputs.sessionwise,
        )
        return runtime


class _CreateFreeSurferIDInputSpec(TraitedSpec):
    subject_id = traits.Str(mandatory=True, desc='BIDS Subject ID')
    session_id = traits.Either(traits.Str, traits.List(traits.Str), None, desc='BIDS session IDs')
    exclude_session = traits.Bool(False, usedefault=True, desc='Do not append session ID')


class _CreateFreeSurferIDOutputSpec(TraitedSpec):
    subject_id = traits.Str(desc='FreeSurfer subject ID')


class CreateFreeSurferID(SimpleInterface):
    input_spec = _CreateFreeSurferIDInputSpec
    output_spec = _CreateFreeSurferIDOutputSpec

    def _run_interface(self, runtime):
        session_id = self.inputs.session_id
        self._results['subject_id'] = _create_fs_id(
            self.inputs.subject_id,
            session_id if isdefined(session_id) else None,
            exclude_session=self.inputs.exclude_session,
        )
        return runtime


def _create_multi_source_file(in_files, sessionwise=False):
    """
    Create a generic source name from multiple input files.

    If sessionwise is True, session information from the first file is retained in the name.

    Examples
    --------
    >>> _create_multi_source_file([
    ...     '/path/to/sub-045_ses-test_T1w.nii.gz',
    ...     '/path/to/sub-045_ses-retest_T1w.nii.gz'])
    '/path/to/sub-045_T1w.nii.gz'
    >>> _create_multi_source_file([
    ...     '/path/to/sub-045_ses-1_run-1_T1w.nii.gz',
    ...     '/path/to/sub-045_ses-1_run-2_T1w.nii.gz'],
    ...     sessionwise=True)
    '/path/to/sub-045_ses-1_T1w.nii.gz'
    """
    import re
    from pathlib import Path

    from nipype.utils.filemanip import filename_to_list

    if not in_files:
        raise ValueError('No BIDS source files were provided')
    if not isinstance(in_files, tuple | list):
        return str(in_files)
    elif len(in_files) == 1:
        return str(in_files[0])

    p = Path(filename_to_list(in_files)[0])
    try:
        subj = re.search(r'(?<=^sub-)[a-zA-Z0-9]*', p.name).group()
        suffix = re.search(r'(?<=_)\w+(?=\.)', p.name).group()
    except AttributeError as e:
        raise AttributeError('Could not extract BIDS information') from e

    prefix = f'sub-{subj}'

    if sessionwise:
        ses = re.search(r'(?<=_ses-)[a-zA-Z0-9]*', p.name)
        if ses:
            prefix += f'_ses-{ses.group()}'
    return str(p.parent / f'{prefix}_{suffix}.nii.gz')


def _create_fs_id(subject_id, session_id=None, *, exclude_session=False):
    """
    Create FreeSurfer subject ID.

    Examples
    --------
    >>> _create_fs_id('01')
    'sub-01'
    >>> _create_fs_id('sub-01')
    'sub-01'
    >>> _create_fs_id('01', 'pre')
    'sub-01_ses-pre'
    >>> _create_fs_id('01', 'pre', exclude_session=True)
    'sub-01'
    """

    if not subject_id.startswith('sub-'):
        subject_id = f'sub-{subject_id}'

    if session_id and not exclude_session:
        ses_str = session_id
        if isinstance(session_id, list):
            ses_str = stringify_sessions(session_id)
        if not ses_str.startswith('ses-'):
            ses_str = f'ses-{ses_str}'
        subject_id += f'_{ses_str}'
    return subject_id
