export namespace main {
	
	export class Status {
	    state: string;
	    message: string;
	    log: string[];
	    dataDir: string;
	    version: string;
	    mode: string;
	
	    static createFrom(source: any = {}) {
	        return new Status(source);
	    }
	
	    constructor(source: any = {}) {
	        if ('string' === typeof source) source = JSON.parse(source);
	        this.state = source["state"];
	        this.message = source["message"];
	        this.log = source["log"];
	        this.dataDir = source["dataDir"];
	        this.version = source["version"];
	        this.mode = source["mode"];
	    }
	}

}

