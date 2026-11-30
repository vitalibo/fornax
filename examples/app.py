from pathlib import Path

import aws_cdk as cdk

from fornax.cdk import FornaxApi

app = cdk.App()
stage = app.node.try_get_context('stage') or 'dev'

stack = cdk.Stack(app, f'Fornax-{stage}')
FornaxApi(stack, 'Api', reports_dir=Path(__file__).parent / 'reports')

app.synth()
