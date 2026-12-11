/**
 * Date: August 29, 2026
 * Summary: Packages the pure Python `versionlib` package as a Lambda layer so it
 *   can be shared across every function (the layer also carries the shared
 *   `common` helpers) without vendoring duplicate copies.
 * Inputs: VersionlibLayerProps (appName, envName).
 * Outputs: layer (lambda.LayerVersion).
 */

import * as path from 'path';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import { Construct } from 'constructs';

export interface VersionlibLayerProps {
  readonly appName: string;
  readonly envName: string;
}

/**
 * Summary: A Lambda layer built from layers/versionlib/python (which contains
 *   the `versionlib` package at its root, per Lambda layer convention).
 * Attributes: layer.
 * Functions: constructor.
 */
export class VersionlibLayer extends Construct {
  public readonly layer: lambda.LayerVersion;

  constructor(scope: Construct, id: string, props: VersionlibLayerProps) {
    super(scope, id);
    this.layer = new lambda.LayerVersion(this, 'Layer', {
      layerVersionName: `${props.appName}-${props.envName}-versionlib`,
      description: 'Engine-agnostic RDS/Aurora version analysis library',
      compatibleRuntimes: [lambda.Runtime.PYTHON_3_14],
      code: lambda.Code.fromAsset(path.join(__dirname, '../../layers/versionlib')),
    });
  }
}
