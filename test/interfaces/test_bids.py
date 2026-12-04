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
"""Test anatomical BIDS interfaces."""

import pytest

from smriprep.interfaces.bids import BIDSSourceFile, CreateFreeSurferID, _create_multi_source_file


@pytest.mark.parametrize(
    ('session_id', 'expected'),
    [
        (None, 'sub-01'),
        ('pre', 'sub-01_ses-pre'),
        (['pre', 'post'], 'sub-01_ses-pre-post'),
    ],
)
def test_create_freesurfer_id(tmp_path, session_id, expected):
    result = CreateFreeSurferID(subject_id='01', session_id=session_id).run(cwd=tmp_path)
    assert result.outputs.subject_id == expected


def test_preserve_session_in_bold_fallback(tmp_path):
    bold = [
        str(tmp_path / 'sub-01_ses-pre_task-rest_run-1_bold.nii.gz'),
        str(tmp_path / 'sub-01_ses-pre_task-rest_run-2_bold.nii.gz'),
    ]
    result = BIDSSourceFile(
        bids_info={'bold': [bold]},
        precomputed={'images': {'t1w_preproc': 'sub-01_desc-preproc_T1w.nii.gz'}},
        sessionwise=True,
    ).run(cwd=tmp_path)
    assert result.outputs.source_file == str(tmp_path / 'sub-01_ses-pre_bold.nii.gz')


def test_use_precomputed_source_without_bold(tmp_path):
    preprocessed = tmp_path / 'sub-01_desc-preproc_T1w.nii.gz'
    result = BIDSSourceFile(
        bids_info={},
        precomputed={'images': {'t1w_preproc': preprocessed}},
    ).run(cwd=tmp_path)
    assert result.outputs.source_file == str(preprocessed)


@pytest.mark.parametrize('bids_info', [{}, {'t1w': []}])
def test_missing_anatomical_source(tmp_path, bids_info):
    with pytest.raises(ValueError, match='No t1w source images'):
        BIDSSourceFile(bids_info=bids_info).run(cwd=tmp_path)


def test_no_files_or_single_path(tmp_path):
    with pytest.raises(ValueError, match='No BIDS source files'):
        _create_multi_source_file([])
    assert _create_multi_source_file(tmp_path) == str(tmp_path)
